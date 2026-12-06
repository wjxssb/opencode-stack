"""Deterministic Office/EPUB/HTML/CSV reader. PDF/images are forbidden here.

The V100 document queue owns all document ML. Explicit format selection and
an import guard prohibit accidental model-backed type detection or inference.
"""
import importlib.abc
import json
from pathlib import Path
import sys

ALLOWED={'doc','docx','ppt','pptx','xls','xlsx','rtf','odt','ods','odp','epub','html','csv','tsv','mhtml','ofd'}
class NoModels(importlib.abc.MetaPathFinder):
    def find_spec(self,fullname,path=None,target=None):
        if fullname.split('.')[0] in {'mineru','torch','onnxruntime','paddle','transformers','magika','modelscope','llama_cpp'}:
            raise RuntimeError('LOCAL_DOCUMENT_MODEL_FORBIDDEN: '+fullname)
        return None

if __name__=='__main__':
    source=Path(sys.argv[1]);suffix=source.suffix.lstrip('.').lower()
    if suffix not in ALLOWED:raise SystemExit('GPU_DOCUMENT_REQUIRED: '+suffix)
    sys.meta_path.insert(0,NoModels())
    import docvortex
    result=docvortex.parse(source,file_suffix=suffix)
    from docvortex.export.files import validate_materialized_assets
    from docvortex.result import RenderArtifact
    from docvortex.render.contracts import RenderFormat
    validate_materialized_assets(result.middle_json,result.assets)
    RenderArtifact(content=result.middle_json.to_json().encode('utf-8'),output_format=RenderFormat.STRUCTURED_CONTENT,mime_type='application/json',assets=result.assets).write(Path(sys.argv[2])/'input.json',overwrite=True)
    print(json.dumps({'engine':'docvortex-native','version':docvortex.__version__,'compute_device':'local_deterministic','model_inference':False}))
