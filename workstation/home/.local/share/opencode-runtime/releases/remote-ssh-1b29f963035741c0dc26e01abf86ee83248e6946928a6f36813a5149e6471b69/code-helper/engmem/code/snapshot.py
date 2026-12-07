"""Bounded repository snapshots, with inspected internal file symlinks only.

Logical names are retained as evidence; parsers index one physical source once.
No directory symlink is traversed. Links and targets are fenced around each read.
"""
import hashlib
import json
import os
from pathlib import Path
import stat

SKIP = {'.git','.venv','venv','node_modules','__pycache__','.codegraph','dist','build','out','coverage','.next'}
EXTENSIONS = {'.py','.ts','.tsx','.mts','.cts','.js','.jsx','.mjs','.cjs'}
MAX_LINK_DEPTH = 8

def permitted(path):
    p=Path(path)
    return p.suffix in EXTENSIONS or p.name in ('package.json','jsconfig.json') or (p.name.startswith('tsconfig') and p.name.endswith('.json'))

def identity(st):
    return {key:getattr(st,'st_'+key) for key in ('dev','ino','mode','size','mtime_ns','ctime_ns')}

def mounts():
    # ismount alone misses same-device bind mounts. Inspect the kernel mount table.
    try:
        rows=Path('/proc/self/mountinfo').read_text().splitlines()
        return {Path(row.split()[4].replace('\\040',' ').replace('\\011','\t').replace('\\012','\n').replace('\\134','\\')) for row in rows}
    except (OSError,IndexError):
        raise ValueError('source_mount_identity_unavailable')

def _relative(root,p):
    """Lexical Path.relative_to as a string; 3.12 pathlib walks every parent for it."""
    root_text,text=str(root),str(p)
    if text==root_text:return '.'
    prefix=root_text.rstrip('/')+'/'
    if not text.startswith(prefix):raise ValueError(f'{text!r} is not in the subpath of {root_text!r}')
    return text[len(prefix):]

def _inside(root,p):
    try:_relative(root,p)
    except ValueError:raise ValueError('source_symlink_scope_escape') from None
    return p

def _target(root,parent,text):
    # Inspect each traversal component, rather than normalizing away an escape.
    if os.path.isabs(text):
        absolute=Path(text)
        if not absolute.is_relative_to(root):raise ValueError('source_symlink_scope_escape')
        parts=list(absolute.relative_to(root).parts);current=root
    else:parts=text.split('/');current=parent
    for index,part in enumerate(parts):
        if part in ('','.'):continue
        current=current.parent if part=='..' else current/part
        _inside(root,current)
        if part!='..' and index<len(parts)-1:
            try:st=current.lstat()
            except OSError:raise ValueError('source_target_unresolved')
            if stat.S_ISLNK(st.st_mode):raise ValueError('source_directory_symlink_unqualified')
    return current

_MOUNT_STRINGS=(None,frozenset())

def _mount_strings(mount_points):
    global _MOUNT_STRINGS
    if _MOUNT_STRINGS[0] is not mount_points:
        _MOUNT_STRINGS=(mount_points,frozenset(str(m) for m in mount_points))
    return _MOUNT_STRINGS[1]

def _ancestors(root,current,root_stat,mount_points):
    """Every directory between a file and the root: real, same device, no mount point.

    Plain strings: two calls per file over every ancestor made pathlib the
    dominant cost of a repository snapshot. `current` is normalized and inside root.
    """
    root_text=str(root);prefix=root_text.rstrip('/')+'/';mount_texts=_mount_strings(mount_points)
    component=os.path.dirname(str(current))
    while component!=root_text:
        if not component.startswith(prefix):raise ValueError('source_symlink_scope_escape')
        try:st=os.lstat(component)
        except OSError:raise ValueError('source_target_unresolved')
        if stat.S_ISLNK(st.st_mode):raise ValueError('source_directory_symlink_unqualified')
        if not stat.S_ISDIR(st.st_mode):raise ValueError('source_target_unresolved')
        if st.st_dev!=root_stat.st_dev or component in mount_texts:raise ValueError('source_mount_escape')
        component=os.path.dirname(component)

def qualify(root,logical,root_stat,mount_points):
    current=_inside(root,logical);hops=[];seen=set()
    while True:
        # Directory symlink components are not a qualified source-file hop.
        _ancestors(root,current,root_stat,mount_points)
        if current in mount_points and current!=root:raise ValueError('source_mount_escape')
        try:st=current.lstat()
        except OSError:raise ValueError('source_target_unresolved')
        if st.st_dev!=root_stat.st_dev:raise ValueError('source_mount_escape')
        if not stat.S_ISLNK(st.st_mode):break
        if current in seen:raise ValueError('source_symlink_cycle')
        seen.add(current)
        if len(hops)>=MAX_LINK_DEPTH:raise ValueError('source_symlink_depth_exceeded')
        try:text=os.readlink(current)
        except OSError:raise ValueError('source_link_uninspectable')
        hops.append({'logical_path':str(current.relative_to(root)),'link_text':text,'link_lstat':identity(st)})
        current=_target(root,current.parent,text)
        if any(p in SKIP or p.startswith('.') for p in current.relative_to(root).parts[:-1]):
            raise ValueError('source_target_scope_unqualified')
    if not stat.S_ISREG(st.st_mode):raise ValueError('source_target_not_regular')
    if not permitted(current):raise ValueError('source_target_type_unqualified')
    resolved=current.resolve(strict=True)
    if resolved!=current:raise ValueError('source_target_identity_unresolved')
    return {'logical_path':_relative(root,logical),
            'link_text':hops[0]['link_text'] if hops else None,
            'link_lstat':hops[0]['link_lstat'] if hops else None,
            'link_hops':hops,'resolved_realpath':str(resolved),
            'physical_path':_relative(root,resolved), 'target_stat':identity(st)}

class Manifest(dict):
    def __init__(self,hashes,evidence,root_identity):
        super().__init__(hashes);self.evidence=evidence;self.root_identity=root_identity
    def __eq__(self,other):
        return isinstance(other,Manifest) and dict.__eq__(self,other) and self.evidence==other.evidence and self.root_identity==other.root_identity
    def __ne__(self,other):return not self==other

def material(manifest):
    return {'hashes':dict(manifest),'source_evidence':manifest.evidence,'repository_identity':manifest.root_identity} if isinstance(manifest,Manifest) else manifest

def digest(manifest):
    return hashlib.sha256(json.dumps(material(manifest),sort_keys=True,separators=(',',':')).encode()).hexdigest()

def snapshot(root, max_files=4000, max_bytes=64*1024*1024):
    root=Path(root).resolve(strict=True);root_stat=root.stat();mount_points=mounts()
    hashes,texts,evidence={}, {}, {};total=0
    for directory, dirs, names in os.walk(root,followlinks=False):
        directory=Path(directory)
        # A source-shaped symlink to a directory must be rejected, not skipped.
        names+= [d for d in dirs if (directory/d).is_symlink() and permitted(d)]
        dirs[:]=sorted(d for d in dirs if d not in SKIP and not d.startswith('.') and not (directory/d).is_symlink())
        for name in sorted(names):
            p=directory/name
            if not permitted(p):continue
            if len(hashes)>=max_files:raise ValueError('source_budget_exceeded')
            before=qualify(root,p,root_stat,mount_points)
            physical=Path(before['resolved_realpath'])
            fd=os.open(physical,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
            try:
                opened=os.fstat(fd)
                if identity(opened)!=before['target_stat'] or not stat.S_ISREG(opened.st_mode):raise ValueError('source_changed_during_snapshot')
                if opened.st_size>max_bytes-total:raise ValueError('source_budget_exceeded')
                chunks=[];size=0
                while True:
                    chunk=os.read(fd,min(1024*1024,max_bytes-total-size+1))
                    if not chunk:break
                    chunks.append(chunk);size+=len(chunk)
                    if total+size>max_bytes:raise ValueError('source_budget_exceeded')
                raw=b''.join(chunks)
                if identity(os.fstat(fd))!=before['target_stat']:raise ValueError('source_changed_during_snapshot')
            finally:os.close(fd)
            if qualify(root,p,root_stat,mount_points)!=before:raise ValueError('source_changed_during_snapshot')
            total+=len(raw)
            rel=str(p.relative_to(root));content=hashlib.sha256(raw).hexdigest()
            hashes[rel]=content;evidence[rel]={**before,'target_content_hash':content}
            texts.setdefault(before['physical_path'],raw)
    if root.stat().st_ino!=root_stat.st_ino:raise ValueError('source_changed_during_snapshot')
    # Root directory mtime changes with unrelated scratch files; inode/device is identity.
    root_id={'root':str(root),'dev':root_stat.st_dev,'ino':root_stat.st_ino}
    return Manifest(dict(sorted(hashes.items())),dict(sorted(evidence.items())),root_id),texts
