"""Public LibreOffice UNO control of only the sandbox-private presentation instance."""
import json,sys,time
import uno
context=uno.getComponentContext()
resolver=context.ServiceManager.createInstanceWithContext('com.sun.star.bridge.UnoUrlResolver',context)
remote=None
for _ in range(30):
    try:remote=resolver.resolve('uno:pipe,name=ovr_document;urp;StarOffice.ComponentContext');break
    except Exception:time.sleep(.1)
if remote is None:raise RuntimeError('Private presentation UNO endpoint unavailable')
desktop=remote.ServiceManager.createInstanceWithContext('com.sun.star.frame.Desktop',remote)
document=desktop.getCurrentComponent()
if document is None:raise RuntimeError('Private presentation document unavailable')
presentation=document.getPresentation()
if not presentation.isRunning():presentation.start()
controller=None
for _ in range(30):
    controller=presentation.getController()
    if controller is not None:break
    time.sleep(.1)
if controller is None:raise RuntimeError('Private presentation controller unavailable')
index=int(sys.argv[1]);before=controller.getCurrentSlideIndex();count=controller.getSlideCount();before_state={'active':controller.isActive(),'paused':controller.isPaused(),'running':controller.isRunning()}
if index<0 or index>=count:raise RuntimeError('Slide index outside presentation')
if index==0 and count>1:
    # A fresh headless display may leave the initial slide unpainted until a real slide change.
    controller.gotoSlideIndex(1)
    time.sleep(.15)
controller.gotoSlideIndex(index)
controller.activate()
controller.AlwaysOnTop=True
controller.MouseVisible=False
controller.resume()
time.sleep(.2)
print(json.dumps({'method':'LibreOffice public XSlideShowController','before_slide_index':before,'requested_slide_index':index,'observed_slide_index':controller.getCurrentSlideIndex(),'slide_count':count,'before_state':before_state,'after_state':{'active':controller.isActive(),'paused':controller.isPaused(),'running':controller.isRunning()}}))
