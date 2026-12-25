"""Bounded document parser/renderer. Invoked only inside the adapter's bwrap sandbox."""
import hashlib, importlib.metadata, io, json, math, os, pathlib, resource, select, shutil, subprocess, sys, time, zipfile, re
import xml.etree.ElementTree as ET
START_EPOCH_MS=time.time()*1000

resource.setrlimit(resource.RLIMIT_CPU, (50, 55))
resource.setrlimit(resource.RLIMIT_AS, (2 * 1024**3, 2 * 1024**3))
resource.setrlimit(resource.RLIMIT_FSIZE, (16 * 1024**2, 16 * 1024**2))
resource.setrlimit(resource.RLIMIT_NOFILE, (192, 192))
NS = {'p':'http://schemas.openxmlformats.org/presentationml/2006/main', 'a':'http://schemas.openxmlformats.org/drawingml/2006/main', 'r':'http://schemas.openxmlformats.org/officeDocument/2006/relationships'}
EMU = 12700
# A page is rendered at 216 DPI (3x), its long edge at most 4096 px, and kept lossless: every later view of it (a crop,
# a review's next view) is cut from this raster. 2026-11-22: pages were 108 DPI JPEG q85 (918x1188 for Letter), and
# small print, subscripts and formula detail were blurred before any model saw them.
PAGE_SCALE = 3.0
PAGE_LONG_EDGE = 4096
# A region is the source re-rendered at up to 432 DPI, bounded by the viewing model's long edge and pixels.
REGION_SCALE = 6.0
REGION_LONG_EDGE = 1568
# A page whose PNG passes this (a photograph filling it) is kept as JPEG q92 4:4:4 at the same size; every file stays
# under the 16 MiB RLIMIT_FSIZE above and the store's 16 MiB artifact limit.
PNG_LIMIT = 8 * 1024**2
FILE_LIMIT = 15 * 1024**2
class DocumentFailure(Exception):
    def __init__(self,code,message):super().__init__(message);self.code=code

def encoded(image, png_limit=PNG_LIMIT):
    """(bytes, extension, encoding): lossless PNG, or JPEG at the same size when the PNG passes png_limit."""
    buffer = io.BytesIO(); image.save(buffer, format='PNG', compress_level=6)
    if buffer.tell() <= png_limit: return buffer.getvalue(), 'png', 'png'
    for quality in (92, 85):
        buffer = io.BytesIO(); image.save(buffer, format='JPEG', quality=quality, subsampling=0, optimize=True)
        if buffer.tell() <= FILE_LIMIT: return buffer.getvalue(), 'jpg', f'jpeg-q{quality}-444'
    raise DocumentFailure('DOCUMENT_RENDER_BUDGET', f'a {image.width}x{image.height} render exceeds {FILE_LIMIT} bytes even as JPEG')

def selection(indices, total, max_pages, regions, noun):
    """Pages (or slides) to render: the requested or leading ones, and every page a region is on, which is never left out
    for want of budget. Returns (selected, added): added are region pages that were not otherwise selected."""
    wanted = sorted({b.get('page', b.get('slide')) for b in regions or []})
    if any(not isinstance(n, int) or n < 1 or n > total for n in wanted): raise ValueError(f'region {noun} out of range: the document has {total} {noun}s')
    base = list(indices) if indices else list(range(1, min(total, max_pages) + 1))
    if any(x < 1 or x > total for x in base): raise ValueError(f'{noun} selector out of range')
    chosen = wanted + [n for n in base if n not in wanted]
    return sorted(chosen[:max(max_pages, len(wanted))]), [n for n in wanted if n not in base[:max_pages]]

def local(tag): return tag.rsplit('}', 1)[-1]
def bounded_text(value): return str(value or '')[:2000]
def bbox(x, y, w, h): return dict(x=round(float(x),3), y=round(float(y),3), width=round(float(w),3), height=round(float(h),3))
def run(args, timeout=25, env=None):
    p = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, env=env)
    if p.returncode: raise DocumentFailure('DOCUMENT_RENDER_FAILED','renderer failed: '+p.stderr.decode(errors='replace')[:600])
    return (p.stdout+p.stderr).decode(errors='replace')[:3000]

def versions():
    out = {}
    for name in ['pypdf','pypdfium2','pdfplumber','python-pptx','Pillow','lxml']:
        dist = importlib.metadata.distribution(name)
        out[name] = {'version':dist.version,'license':bounded_text(dist.metadata.get('License-Expression') or dist.metadata.get('License')),
            'record_sha256':hashlib.sha256((dist.read_text('RECORD') or '').encode()).hexdigest()}
    return out

def cell_box(cell,w,h):
  # The same cells as src/aim.js: eight on the long side, half a cell of padding, clipped to the page.
  short=max(2,math.floor(8*min(w,h)/max(w,h)+.5));columns,rows=(8,short) if w>=h else (short,8)
  found=re.fullmatch(r'([A-Za-z])(\d+)(?::([A-Za-z])(\d+))?',cell.strip())
  if not found:raise ValueError('requested cell is not on the page grid')
  first,second=(found[1].upper(),int(found[2])),((found[3] or found[1]).upper(),int(found[4] or found[2]))
  left,right=sorted((ord(first[0])-65,ord(second[0])-65));top,bottom=sorted((first[1]-1,second[1]-1))
  if right>=columns or bottom>=rows or top<0:raise ValueError(f'requested cell {cell} is not on the page grid A1 to {chr(64+columns)}{rows}')
  x,y=max(0,(left-.5)*w/columns),max(0,(top-.5)*h/rows)
  return {'x':x,'y':y,'width':min(w,(right+1.5)*w/columns)-x,'height':min(h,(bottom+1.5)*h/rows)-y}

def pdf_capture(file, output, indices, max_pages, prefix='page',regions=None,region_long_edge=REGION_LONG_EDGE,region_max_pixels=None):
    import pdfplumber, pypdf, pypdfium2
    from PIL import Image
    result = {'pages':[], 'findings':[], 'warnings':[], 'files':[], 'parser':'pdfplumber+pypdf', 'renderer':'pdfium', 'coordinates':'points, top-left, rotated page'}
    reader = pypdf.PdfReader(file, strict=True)
    if reader.is_encrypted: raise ValueError('encrypted PDFs require prior authorized decryption')
    total = len(reader.pages)
    noun = 'slide' if prefix == 'slide' else 'page'
    selected, added = selection(indices, total, max_pages, regions, noun)
    result['total_pages'] = total
    result['omitted_pages'] = total-len(selected)
    if result['omitted_pages']: result['warnings'].append({'code':'PAGE_BUDGET','omitted':result['omitted_pages']})
    if added: result['warnings'].append({'code':'REGION_PAGES_ADDED',noun+'s':added,'message':f'Requested regions are on {noun}s that were not selected; those {noun}s were rendered as well.'})
    pdf = pypdfium2.PdfDocument(file)
    with pdfplumber.open(file) as doc:
      for number in selected:
        page = doc.pages[number-1]; raw = reader.pages[number-1]
        w,h = float(page.width),float(page.height)
        if w<=0 or h<=0 or max(w,h)>14400: raise ValueError('page dimensions exceed render budget')
        fonts = sorted({str(c.get('fontname','')) for c in page.chars})[:100]
        words = page.extract_words(extra_attrs=['fontname','size','non_stroking_color'])
        elements = []
        for i,c in enumerate(words[:1500]):
          box=bbox(c['x0'],c['top'],c['x1']-c['x0'],c['bottom']-c['top'])
          elements.append({'id':f'p{number}w{i}','text':bounded_text(c['text']),'font':c['fontname'],'font_size':round(c['size'],3),'color':c.get('non_stroking_color'),'bbox':box})
          if box['x']<-.5 or box['y']<-.5 or box['x']+box['width']>w+.5 or box['y']+box['height']>h+.5:
            result['findings'].append({'category':'document_out_of_bounds','description':'PDF text extends beyond the visible page boundary.','page':number,'bbox':box,'element':f'p{number}w{i}'})
        vectors=[{'kind':c.get('object_type'),'bbox':bbox(c.get('x0',0),c.get('top',0),c.get('width',0),c.get('height',0)), 'linewidth':c.get('linewidth')} for c in (page.lines+page.rects+page.curves)[:300]]
        images=[{'name':bounded_text(c.get('name')),'bbox':bbox(c['x0'],c['top'],c['width'],c['height']),'pixel_size':c.get('srcsize'),'bits':c.get('bits'),'colorspace':bounded_text(c.get('colorspace'))} for c in page.images[:100]]
        annotations=[]
        for a in raw.get('/Annots',[])[:100]:
          a=a.get_object(); action=a.get('/A',{})
          if hasattr(action,'get_object'): action=action.get_object()
          annotations.append({'type':str(a.get('/Subtype','')),'rect_pdf_user_space':[float(v) for v in a.get('/Rect',[])], 'uri':bounded_text(action.get('/URI','')),'contents':bounded_text(a.get('/Contents',''))})
        scale=min(PAGE_SCALE,PAGE_LONG_EDGE/max(w,h)); bitmap=pdf[number-1].render(scale=scale)
        try:image=bitmap.to_pil().convert('RGB')
        finally:bitmap.close()
        data,extension,encoding=encoded(image); name=f'{prefix}-{number}.{extension}'; (output/name).write_bytes(data)
        thumb=image.copy(); thumb.thumbnail((320,320)); thumbname=f'{prefix}-{number}-thumb.jpg'; thumb.save(output/thumbname,quality=75)
        result['files'].append({'path':name,'kind':'page','page':number,'width':image.width,'height':image.height,'coordinate_space':'pdf-display-points-top-left','render':{'method':'source-pdf-page','dpi':round(scale*72,3),'page_width':w,'page_height':h,'encoding':encoding}})
        later=[{'path':thumbname,'kind':'thumbnail','page':number,'width':thumb.width,'height':thumb.height}]
        crops=[]
        for i,c in enumerate(elements[:3]):
          b=c['bbox']; region=(max(0,int(b['x']*scale)-6),max(0,int(b['y']*scale)-6),min(image.width,int((b['x']+b['width'])*scale)+6),min(image.height,int((b['y']+b['height'])*scale)+6))
          if region[2]<=region[0] or region[3]<=region[1]: continue
          crop=image.crop(region); data,extension,_=encoded(crop); cname=f'{prefix}-{number}-crop-{i}.{extension}';(output/cname).write_bytes(data)
          later.append({'path':cname,'kind':'crop','page':number,'bbox':b,'width':crop.width,'height':crop.height}); crops.append(cname)
        del image
        for i,b in enumerate(regions or []):
          if b.get('page',b.get('slide'))!=number:continue
          aim={k:b[k] for k in ('area','cell','label') if k in b}
          if 'area' in b:  # thousandths of the page as it is seen, a little wider than named (src/aim.js)
            l,t,r,m=(min(1000,max(0,v+s))/1000 for v,s in zip(b['area'],(-15,-15,15,15)))
            b={**b,'x':l*w,'y':t*h,'width':(r-l)*w,'height':(m-t)*h}
          if 'cell' in b:b={**b,**cell_box(b['cell'],w,h)}
          if b['x']<0 or b['y']<0 or b['x']+b['width']>w+.5 or b['y']+b['height']>h+.5:raise ValueError('requested crop extends outside page')
          # Render the selected source region again, rather than enlarging a
          # low-resolution page preview. PDFium clips during rendering, keeping
          # both the raster allocation and the visible region bounded.
          x,y=max(0,b['x']),max(0,b['y'])
          right,bottom=min(w,b['x']+b['width']),min(h,b['y']+b['height'])
          if right<=x or bottom<=y:raise ValueError('requested crop has no visible area')
          # As large as the viewing model takes it (its long edge and pixels), never past 432 DPI.
          region_scale=min(REGION_SCALE,region_long_edge/max(right-x,bottom-y),*([math.sqrt(region_max_pixels/((right-x)*(bottom-y)))] if region_max_pixels else []))
          bitmap=pdf[number-1].render(scale=region_scale,crop=(x,h-bottom,w-right,y))
          try:crop=bitmap.to_pil().convert('RGB')
          finally:bitmap.close()
          effective=bbox(x,y,right-x,bottom-y)
          data,extension,encoding=encoded(crop);cname=f'{prefix}-{number}-region-{i}.{extension}';(output/cname).write_bytes(data)
          result['files'].append({**({'aim':aim} if aim else {}),'path':cname,'kind':'region','page':number,'bbox':effective,'width':crop.width,'height':crop.height,'coordinate_space':'pdf-display-points-top-left','render':{'method':'source-pdf-region','dpi':round(region_scale*72,3),'page_width':w,'page_height':h,'requested_bbox':b,'effective_bbox':effective,'pixel_rounding':'PDFium ceil at crop edges','long_edge_limit':region_long_edge,**({'pixel_limit':region_max_pixels} if region_max_pixels else {}),'encoding':encoding}});crops.append(cname)
          del crop
        result['files'].extend(later)
        for i,c in enumerate(images):
          b=c['bbox']
          if b['x']<-.5 or b['y']<-.5 or b['x']+b['width']>w+.5 or b['y']+b['height']>h+.5:result['findings'].append({'category':'document_image_out_of_bounds','description':'PDF image extends beyond the visible page boundary.','page':number,'bbox':b,'element':f'p{number}image{i}'})
        # Measurements do not assert subjective page quality or guessed reading order.
        layout={'text_bbox_area_ratio':round(sum(e['bbox']['width']*e['bbox']['height'] for e in elements)/(w*h),4),'font_sizes':sorted({e['font_size'] for e in elements}),'text_left_edges':sorted({round(e['bbox']['x']) for e in elements})[:100],'image_area_ratio':round(sum(i['bbox']['width']*i['bbox']['height'] for i in images)/(w*h),4)}
        for e in elements:
          if e['font_size']<5 and len(e['text'])>2:result['findings'].append({'category':'document_tiny_text','description':'Text font is below 5 points; inspect readability at intended display/print size.','page':number,'bbox':e['bbox'],'element':e['id']})
        result['pages'].append({'page':number,'width':w,'height':h,'rotation':int(raw.get('/Rotate',0)),'fonts':fonts,'elements':elements,'images':images,'vectors':vectors,'annotations':annotations,'layout_metrics':layout,'text':bounded_text(page.extract_text()), 'omitted':{'words':max(0,len(words)-1500),'vectors':max(0,len(page.lines+page.rects+page.curves)-300),'images':max(0,len(page.images)-100)},'crops':crops})
        page.close()
    pdf.close()
    return result

def xml(zipper, name):
    data=zipper.read(name)
    if b'<!DOCTYPE' in data.upper() or b'<!ENTITY' in data.upper(): raise ValueError('XML entity declarations are prohibited')
    return ET.fromstring(data)

def relationships(zipper,name):
    if name not in zipper.namelist(): return []
    return [dict(id=r.get('Id'),target=r.get('Target'),type=r.get('Type','').rsplit('/',1)[-1],external=r.get('TargetMode')=='External') for r in xml(zipper,name)]

def part_target(parent,target):
    import posixpath
    return posixpath.normpath(posixpath.join(posixpath.dirname(parent),target)).lstrip('/')

def pptx_structure(file,indices,max_pages,regions=None):
  result={'slides':[],'warnings':[],'findings':[],'coordinates':'points, top-left; groups flagged when transforms are unsupported'}
  with zipfile.ZipFile(file) as z:
    infos=z.infolist()
    if len(infos)>4000 or sum(i.file_size for i in infos)>128*1024**2 or any(i.file_size>16*1024**2 or (i.file_size>1024**2 and i.file_size>max(i.compress_size,1)*200) for i in infos): raise ValueError('OOXML archive exceeds expansion budget')
    if any('vbaproject' in i.filename.lower() for i in infos): raise ValueError('macro-enabled presentations are unsupported')
    root=xml(z,'ppt/presentation.xml'); size=root.find('p:sldSz',NS); width=int(size.get('cx'))/EMU; height=int(size.get('cy'))/EMU
    rels=relationships(z,'ppt/_rels/presentation.xml.rels'); relmap={r['id']:r for r in rels}
    order=root.findall('p:sldIdLst/p:sldId',NS); result.update(total_slides=len(order),width=width,height=height)
    # The same slides as the rendering (pdf_capture), regions' slides included.
    selected,_=selection(indices,len(order),max_pages,regions,'slide'); result['omitted_slides']=len(order)-len(selected)
    result['themes']=[{'part':i.filename,'sha256':hashlib.sha256(z.read(i)).hexdigest(),'colors':[{'name':local(c.tag),'value':next(iter(c)).attrib} for c in xml(z,i.filename).findall('a:themeElements/a:clrScheme/*',NS)][:20]} for i in infos if i.filename.startswith('ppt/theme/theme') and i.filename.endswith('.xml')][:30]
    result['masters']=[{'part':i.filename,'sha256':hashlib.sha256(z.read(i)).hexdigest()} for i in infos if i.filename.startswith('ppt/slideMasters/slideMaster') and i.filename.endswith('.xml')][:30]
    result['media']=[{'part':i.filename,'bytes':i.file_size,'sha256':hashlib.sha256(z.read(i)).hexdigest()} for i in infos if i.filename.startswith('ppt/media/')][:100]
    for n in selected:
      rel=relmap[order[n-1].get('{'+NS['r']+'}id')]
      if rel['external']: raise ValueError('external slide relationship unsupported')
      part=part_target('ppt/presentation.xml',rel['target']); slide=xml(z,part)
      relpath=str(pathlib.PurePosixPath(part).parent/'_rels'/(pathlib.PurePosixPath(part).name+'.rels')); sr=relationships(z,relpath)
      shapes=[]; shape_nodes=slide.findall('p:cSld/p:spTree/*',NS)
      for i,s in enumerate(shape_nodes[:500]):
        if local(s.tag) in ['nvGrpSpPr','grpSpPr']: continue
        xform=s.find('.//a:xfrm',NS)
        if xform is None: xform=s.find('p:xfrm',NS)
        off=xform.find('a:off',NS) if xform is not None else None; ext=xform.find('a:ext',NS) if xform is not None else None
        box=bbox(int(off.get('x',0))/EMU,int(off.get('y',0))/EMU,int(ext.get('cx',0))/EMU,int(ext.get('cy',0))/EMU) if off is not None and ext is not None else None
        nv=s.find('.//p:cNvPr',NS); text='\n'.join(t.text or '' for t in s.findall('.//a:t',NS))
        item={'id':nv.get('id') if nv is not None else str(i),'name':nv.get('name') if nv is not None else '', 'type':local(s.tag),'text':bounded_text(text),'bbox':box,'rotation_degrees':int(xform.get('rot',0))/60000 if xform is not None else 0,
          'fonts':[dict(font=r.get('typeface')) for r in s.findall('.//a:latin',NS)][:50], 'font_sizes':[int(r.get('sz'))/100 for r in s.findall('.//a:rPr',NS) if r.get('sz')][:50],
          'relationships':[{'attribute':local(k),'id':v} for node in s.iter() for k,v in node.attrib.items() if k.startswith('{'+NS['r']+'}')][:50], 'group_transform_supported':local(s.tag)!='grpSp'}
        shapes.append(item)
        if box and local(s.tag)!='grpSp' and (box['x']<-.5 or box['y']<-.5 or box['x']+box['width']>width+.5 or box['y']+box['height']>height+.5): result['findings'].append({'category':'document_out_of_bounds','description':'Presentation shape extends beyond the slide boundary.','slide':n,'bbox':box,'element':item['id']})
      transition=slide.find('p:transition',NS); timing=slide.find('p:timing',NS)
      transitions={'attributes':transition.attrib,'effects':[local(c.tag) for c in transition]} if transition is not None else None
      animations=[{'type':local(c.tag),'attributes':dict(c.attrib)} for c in timing.iter()][:300] if timing is not None else []
      charts=[]
      for r in sr:
        if r['type']=='chart' and not r['external']:
          chartpart=part_target(part,r['target']); chart=xml(z,chartpart)
          charts.append({'part':chartpart,'types':sorted({local(c.tag) for c in chart.iter() if local(c.tag).endswith('Chart')}),'cached_values':[bounded_text(c.text) for c in chart.iter() if local(c.tag)=='v'][:300]})
      result['slides'].append({'slide':n,'part':part,'shapes':shapes,'relationships':sr[:300],'layout':[r for r in sr if r['type']=='slideLayout'],'charts':charts,'transition':transitions,'animation':animations,'omitted_shapes':max(0,len(shape_nodes)-500)})
    if result['omitted_slides']:result['warnings'].append({'code':'SLIDE_BUDGET','omitted':result['omitted_slides']})
  return result

def office_env(output):
    return dict(os.environ, HOME=str(output), XDG_CONFIG_HOME=str(output/'config'),XDG_CACHE_HOME=str(output/'cache'), SAL_USE_VCLPLUGIN='svp',SAL_DISABLE_OPENCL='1',SAL_DISABLEGL='1',SAL_DISABLESKIA='1', LIBGL_ALWAYS_SOFTWARE='1',GALLIUM_DRIVER='llvmpipe',LP_NUM_THREADS='1',__EGL_VENDOR_LIBRARY_FILENAMES='/usr/share/glvnd/egl_vendor.d/50_mesa.json')

def profile(output,name):
    folder=output/name; (folder/'user').mkdir(parents=True)
    (folder/'user'/'registrymodifications.xcu').write_text('''<?xml version="1.0"?><oor:items xmlns:oor="http://openoffice.org/2001/registry"><item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop></item><item oor:path="/org.openoffice.Office.Common/Misc"><prop oor:name="ShowTipOfTheDay" oor:op="fuse"><value>false</value></prop></item></oor:items>''')
    return '-env:UserInstallation='+folder.as_uri()

def slideshow(file,output,seconds=3):
    """Fresh X server and LO profile. No access to user's display/session."""
    result={'status':'UNSUPPORTED','method':'isolated Xvfb + openbox + LibreOffice slideshow + ffmpeg/X11','frames':[],'limitations':['PowerPoint animation equivalence is not proven by LibreOffice playback.','Only two slides and return-to-first are sampled; initial paint may be blank until navigation.','Frame times use captured X11 input PTS relative to capture launch; launch-to-acquisition offset is not measured.']}
    env=office_env(output);env['SAL_USE_VCLPLUGIN']='gen';env['SAL_LOG']='+WARN'; xv=lo=wm=None; rd=wr=None; log=xlog=None
    try:
      rd,wr=os.pipe()
      pathlib.Path('/tmp/.X11-unix').mkdir(mode=0o1777,exist_ok=True)
      xlog=open(output/'xvfb.log','w+')
      xv=subprocess.Popen(['/usr/bin/Xvfb','-displayfd',str(wr),'-screen','0','1280x720x24','-nolisten','tcp','-noreset'],pass_fds=[wr],stdout=xlog,stderr=xlog,env=env)
      os.close(wr);wr=None
      if not select.select([rd],[],[],4)[0]: raise ValueError('isolated Xvfb failed to become ready')
      display=os.read(rd,32).decode().strip()
      if not display.isdigit():xlog.seek(0);raise ValueError('Xvfb display unavailable: '+xlog.read()[:500])
      env['DISPLAY']=':'+display
      wm_config=output/'openbox.xml';wm_config.write_text('<openbox_config xmlns="http://openbox.org/3.4/rc"><focus><focusNew>yes</focusNew></focus><desktops><number>1</number></desktops><applications><application class="*"><decor>no</decor></application></applications></openbox_config>')
      wm=subprocess.Popen(['/usr/bin/openbox','--sm-disable','--config-file',str(wm_config)],env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
      time.sleep(.2)
      log=open(output/'slideshow.log','w+')
      lo=subprocess.Popen(['/usr/bin/libreoffice',profile(output,'show-profile'),'--norestore','--nodefault','--nolockcheck','--accept=pipe,name=ovr_document;urp;StarOffice.ComponentContext','--show',file],env=env,stdout=log,stderr=log)
      window=None
      for attempt in range(35):
        if lo.poll() is not None:
          log.seek(0);raise ValueError('LibreOffice slideshow exited before a window was ready: '+log.read()[:500])
        found=subprocess.run(['/usr/bin/xdotool','search','--onlyvisible','--name','^Presenting:'],env=env,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
        if found.returncode==0 and found.stdout.strip(): window=found.stdout.decode().splitlines()[-1]; break
        time.sleep(.1)
      if not window: raise ValueError('LibreOffice slideshow window not observed')
      run(['/usr/bin/xdotool','windowraise',window,'windowfocus',window],env=env,timeout=3)
      time.sleep(2)
      uno_root=env.get('OVR_DOCUMENT_UNO_ROOT')
      def navigate(index):
        bridge_env=dict(env,PYTHONPATH=uno_root+'/usr/lib/python3/dist-packages:'+uno_root+'/usr/lib/libreoffice/program',LD_LIBRARY_PATH='/usr/lib/libreoffice/program',URE_BOOTSTRAP='vnd.sun.star.pathname:/usr/lib/libreoffice/program/fundamentalrc')
        action=json.loads(run(['/usr/bin/python3',str(pathlib.Path(__file__).parent/'uno_control.py'),str(index)],timeout=8,env=bridge_env));action['t_ms']=round(time.time()*1000-START_EPOCH_MS);result.setdefault('actions',[]).append(action)
      frame_times={}
      def record(prefix,action=None):
        if action:action()
        start=time.time()*1000-START_EPOCH_MS;filename=output/(prefix+'-%02d.jpg');logpath=output/(prefix+'-ffmpeg.log')
        with open(logpath,'w') as frame_log:
          child=subprocess.Popen(['/usr/bin/ffmpeg','-hide_banner','-nostats','-loglevel','info','-f','x11grab','-video_size','1280x720','-framerate','2','-i',env['DISPLAY'],'-t',str(seconds),'-frames:v',str(seconds*2),'-vf','showinfo','-threads','1','-q:v','4',str(filename)],env=env,stdout=subprocess.DEVNULL,stderr=frame_log)
          try:
            if child.wait(timeout=seconds+5):raise ValueError('slideshow frame capture failed')
          finally:
            if child.poll() is None:child.kill();child.wait()
        for n,pts in re.findall(r'\bn:\s*(\d+).*?\bpts_time:([0-9.e+-]+)',logpath.read_text()):frame_times[f'{prefix}-{int(n)+1:02}.jpg']={'t_ms':max(0,round(start+float(pts)*1000))}
      if uno_root:navigate(0)
      else:
        run(['/usr/bin/xdotool','key','Right'],env=env,timeout=3);time.sleep(.3);run(['/usr/bin/xdotool','key','Home'],env=env,timeout=3)
      time.sleep(.4)
      result['windows']=run(['/usr/bin/xwininfo','-root','-tree'],env=env,timeout=3)[-2000:]
      libraries={}
      for maps in pathlib.Path('/proc').glob('[0-9]*/maps'):
        try:
          for line in maps.read_text().splitlines():
            name=line.rsplit(' ',1)[-1]
            if name.endswith(('libsdlo.so','libslideshowlo.so','libsduilo.so')) and name not in libraries:libraries[name]=hashlib.sha256(pathlib.Path(name).read_bytes()).hexdigest()
        except (OSError,PermissionError):pass
      result['loaded_libraries']=libraries
      record('show')
      # Advance on exactly the isolated window; user display is never addressed.
      if uno_root and result['actions'][0]['slide_count']>1:
        record('show-advance',lambda:navigate(1));record('show-return',lambda:navigate(0))
      elif not uno_root:record('show-advance',lambda:run(['/usr/bin/xdotool','windowfocus',window,'key','Next'],env=env,timeout=3))
      files=sorted(output.glob('show-*.jpg'))
      from PIL import Image,ImageStat,ImageChops
      # Static slide renders (PNG, or JPEG for a photographic slide) in slide order: slide-10 is not the second slide.
      renders=[p for p in output.glob('slide-*') if re.fullmatch(r'slide-\d+\.(?:png|jpg)',p.name)]
      references=[Image.open(p).convert('RGB').resize((160,90)) for p in sorted(renders,key=lambda p:int(p.stem.split('-')[1]))][:2]
      for i,f in enumerate(files):
        im=Image.open(f); variance=sum(ImageStat.Stat(im).var)
        distance=min((sum(ImageStat.Stat(ImageChops.difference(im.convert('RGB').resize((160,90)),ref)).mean)/3 for ref in references),default=255)
        distances=[sum(ImageStat.Stat(ImageChops.difference(im.convert('RGB').resize((160,90)),ref)).mean)/3 for ref in references]
        nearest=distances.index(min(distances))+1 if distances and min(distances)<35 else None
        result['frames'].append({'path':f.name,'kind':'slideshow',**frame_times.get(f.name,{'t_ms':max(0,round(f.stat().st_mtime_ns/1000000-START_EPOCH_MS))}),'timestamp_basis':'ffmpeg-x11grab-presentation-time' if f.name in frame_times else 'captured-frame-file-write-time','width':im.width,'height':im.height,'pixel_variance':round(variance,3),'static_scene_distance':round(distance,3),'nearest_static_slide':nearest})
      if not files or not any(f['pixel_variance']>10 for f in result['frames']): raise ValueError('slideshow has no independently visible nonblank pixels')
      result['status']='PARTIAL'; result['window_observed']=True; result['unique_frames']=len({hashlib.sha256(f.read_bytes()).hexdigest() for f in files})
      result['matched_slides']=sorted({f['nearest_static_slide'] for f in result['frames'] if f['nearest_static_slide'] is not None});result['unmatched_slides']=[n for n in range(1,len(references)+1) if n not in result['matched_slides']]
      if not any(f['static_scene_distance']<35 for f in result['frames']):
        result['status']='UNSUPPORTED';result['reason']='A slideshow window was captured, but no sampled frame matched document content. Static rendering and timing metadata remain available.'
        for f in result['frames']:f['kind']='slideshow-diagnostic'
      log.seek(0);result['renderer_log']=log.read()[-5000:]
    except Exception as e: result['reason']=bounded_text(e)
    finally:
      for child in [lo,wm,xv]:
        if child and child.poll() is None:
          child.terminate()
          try:child.wait(timeout=2)
          except subprocess.TimeoutExpired:child.kill();child.wait()
      for fd in [rd,wr]:
        if fd is not None:os.close(fd)
      if log:log.close()
      if xlog:xlog.close()
    return result

def main():
    global START_EPOCH_MS
    request=json.load(sys.stdin);START_EPOCH_MS=request.get('start_epoch_ms',START_EPOCH_MS); file=request['path']; output=pathlib.Path(request['output']); maximum=request.get('max_pages',12)
    # The viewing model's limits for regions (src/view-limits.js); without them the fixed 1568 px.
    edge,pixels=request.get('region_long_edge',REGION_LONG_EDGE),request.get('region_max_pixels')
    if type(edge) is not int or not 64<=edge<=16384 or (pixels is not None and (type(pixels) is not int or pixels<1)):raise ValueError('region limits must be whole pixels')
    sizing={'region_long_edge':edge,'region_max_pixels':pixels}
    if request['kind']=='pdf':
      result=pdf_capture(file,output,request.get('pages'),maximum,regions=request.get('regions'),**sizing)
      result['capabilities']={'structure':'SUPPORTED','render':'SUPPORTED','layout_geometry':'SUPPORTED','subjective_design':'NOT_MEASURED'}
    else:
      result=pptx_structure(file,request.get('slides'),maximum,request.get('regions'))
      result['libreoffice_version']=run(['/usr/bin/libreoffice','--version'],timeout=5,env=office_env(output)).strip()
      convert_log=run(['/usr/bin/libreoffice',profile(output,'convert-profile'),'--headless','--norestore','--convert-to','pdf:impress_pdf_Export','--outdir',str(output),file],env=office_env(output),timeout=25)
      rendered=output/(pathlib.Path(file).stem+'.pdf')
      if not rendered.is_file(): raise DocumentFailure('DOCUMENT_RENDER_FAILED','LibreOffice produced no PDF rendering: '+convert_log)
      pdf=pdf_capture(str(rendered),output,request.get('slides'),maximum,prefix='slide',regions=request.get('regions'),**sizing)
      result['rendered_pdf']=rendered.name;result['rendered_pages']=pdf['pages'];result['files']=pdf['files'];result['warnings']+=pdf['warnings']
      result['slideshow']=slideshow(file,output) if request.get('slideshow',False) else {'status':'NOT_TESTED','reason':'Experimental slideshow requires explicit slideshow:true; static rendering is available.','frames':[]}
      result['files']+=result['slideshow']['frames']
      result['capabilities']={'structure':'SUPPORTED','static_render':'SUPPORTED','slideshow':result['slideshow']['status'],'powerpoint_animation_equivalence':'NOT_PROVEN','group_shape_geometry':'PARTIAL','subjective_design':'NOT_MEASURED'}
      if any(s['animation'] or s['transition'] for s in result['slides']):result['warnings'].append({'code':'ANIMATION_FIDELITY_UNPROVEN','message':'OOXML timing metadata and LibreOffice playback retained; unsupported native PowerPoint effects require the originating application. Static page rendering is not animation evidence.'})
    result['dependencies']=versions()
    own=resource.getrusage(resource.RUSAGE_SELF);children=resource.getrusage(resource.RUSAGE_CHILDREN)
    result['resource_metrics']={'user_cpu_s':round(own.ru_utime+children.ru_utime,4),'system_cpu_s':round(own.ru_stime+children.ru_stime,4),'largest_process_peak_rss_kib':max(own.ru_maxrss,children.ru_maxrss),'aggregate_peak_rss':'NOT_MEASURED','analysis_latency':'NOT_MEASURED','model_calls':0,'provider_image_bytes':0}
    if result.get('slideshow',{}).get('unmatched_slides'):result['warnings'].append({'code':'SLIDESHOW_PARTIAL_SCENE_COVERAGE','unmatched_slides':result['slideshow']['unmatched_slides'],'message':'Controller state changed, but these slide scenes were not independently matched in sampled pixels. Use static renders; transition/animation fidelity remains unproven.'})
    (output/'structure.json').write_text(json.dumps(result,ensure_ascii=False,default=str))
    print(json.dumps({'ok':True,'manifest':'structure.json'}))

try:main()
except Exception as e:
    code=getattr(e,'code','DEPENDENCY_MISSING' if isinstance(e,ModuleNotFoundError) else 'DOCUMENT_RENDER_TIMEOUT' if isinstance(e,subprocess.TimeoutExpired) else 'DOCUMENT_PARSE_FAILED')
    print(json.dumps({'ok':False,'code':code,'message':str(e)[:600]}));sys.exit(0)
