import base64
import copy
import hashlib
import json
import unittest

from engmem.sources.acp_material import FORMAT, PAGE_BYTES, accept_page, page_id, resolve_capture, unpack
from engmem.sources.owner import PrivacyRef


def fixture(raw, identity='a'*64):
    data=raw.encode();digest=hashlib.sha256(data).hexdigest();refs=[];pages={}
    for index,start in enumerate(range(0,len(data),PAGE_BYTES)):
        block=data[start:start+PAGE_BYTES];part=hashlib.sha256(block).hexdigest();pid=page_id(identity,digest,index,part)
        ref=dict(id=pid,index=index,bytes=len(block),sha256=part);refs.append(ref)
        page={**ref,'identity':identity,'raw_sha256':digest,'data_base64':base64.b64encode(block).decode()}
        assert len(json.dumps({'surface':'acp_material','page':page}).encode())<1024*1024
        pages[pid]=accept_page(page)
    return dict(raw_sha256=digest,raw_bytes=len(data),pages=refs),pages


class ACPMaterialPages(unittest.TestCase):
    def test_original_above_eight_mib_roundtrips_all_media_and_unicode_losslessly(self):
        raw=json.dumps([{'role':'user','content':[{'text':'原质量"\\'*100000},
            *[{'mime':mime,'data':'a'*(3*1024*1024)} for mime in ['image/png','audio/wav','video/mp4']]]}],ensure_ascii=False)
        self.assertGreater(len(raw.encode()),8*1024*1024)
        ref,pages=fixture(raw)
        self.assertEqual(unpack('a'*64,ref,pages),raw)
        value=resolve_capture({'identity':'a'*64,'originals_format':FORMAT,'originals':[{'source_id':'one',**ref}]},pages)
        self.assertEqual(value['originals'][0]['raw_json'],raw)
        privacy=PrivacyRef.from_material('a'*64,[ref],pages,'c'*64)
        self.assertEqual(privacy.raws(),(raw,));self.assertEqual(privacy.values(),[json.loads(raw)])
        self.assertIn('1 originals',repr(privacy))

    def test_missing_reordered_foreign_corrupt_pages_never_pass(self):
        raw=json.dumps(['原'*400000],ensure_ascii=False);ref,pages=fixture(raw)
        for bad in [{},dict(pages)]:
            if bad:bad[next(iter(bad))]={**bad[next(iter(bad))],'identity':'b'*64}
            with self.assertRaises(ValueError):unpack('a'*64,ref,bad)
        for bad in [{**ref,'pages':list(reversed(ref['pages']))},{**ref,'raw_sha256':'b'*64}]:
            with self.assertRaises(ValueError):unpack('a'*64,bad,pages)
        first=next(iter(pages));bad=dict(pages);bad[first]={**bad[first],'bytes':1}
        with self.assertRaises(ValueError):unpack('a'*64,ref,bad)

    def test_legacy_inline_capture_is_unchanged(self):
        old={'identity':'a'*64,'originals':[{'raw_json':'[]'}]}
        self.assertIs(resolve_capture(old,{}),old)


class ACPMaterialConsumer(unittest.TestCase):
    def case(self, raw, *, unavailable=False):
        from engmem.tests.test_incremental_export import test_owner_fixture
        from engmem.sources.owner import PrivacyRef
        import zlib
        case=test_owner_fixture();self.addCleanup(case.doCleanups)
        case.reader.remote=True
        case.session();case.append(row=case.row('source request',mid='msg_src'))
        binding={'scope':'main','hostSessionID':'ses_epoch','workspace':str(case.root)}
        intent={'surface':'acp','operation_id':'old_commit','operation':'commit','binding':binding}
        case.append(event='owner.coverage_intent',payload=intent)
        if unavailable:
            case.append(event='owner.coverage_completed',payload={'surface':'acp','operation_id':'old_commit','unavailable':True},source_gaps=[{'code':'owner_coverage_material_budget'}])
        reference,pages=fixture(raw)
        for page in pages.values():
            body={k:v for k,v in page.items() if k!='packed_data'}
            body['data_base64']=base64.b64encode(zlib.decompress(page['packed_data'])).decode()
            case.append(event='owner.coverage_material',payload={'surface':'acp_material','operation_id':'material_'+page['id'],'page':body})
        result={**intent,'identity':'a'*64,'originals_format':FORMAT,'outcome':'reconciled' if unavailable else 'completed',
            'originals':[{'source':{'messageID':'msg_src'},'source_id':'source',**reference}]}
        if unavailable:result['reconciliation']={'original_outcome':'unknown','mutation_replayed':False,'witness':'current_verified_official_CAS'}
        entry=case.append(event='owner.coverage_completed',payload=result)
        # This is the consumer/PrivacyRef contract test. Official CAS proof is independently tested in Native.
        case.reader.acp_reader=type('V',(),{'verify_history':lambda self,captures,fingerprint=None:{'status':'verified'}})()
        return case,entry

    def test_paged_original_reaches_privacy_scanner_at_original_quality(self):
        from engmem.sources.owner import PrivacyRef
        from engmem.turn_start import Privacy
        from engmem.privacy import Redactor
        raw=json.dumps([{'role':'user','content':'<private>original hidden instruction</private>'+'中'*(400000)}],ensure_ascii=False)
        case,entry=self.case(raw);value=case.reader.snapshot('ses_epoch')
        self.assertEqual(value['gaps'],[])
        refs=[item for item in value['privacy_inputs'] if isinstance(item,PrivacyRef)]
        self.assertEqual(refs[0].raws(),(raw,));self.assertEqual(refs[0].digest,entry['sha256'])
        self.assertTrue(Privacy(Redactor(b'r'*32))(refs[0],0))
        self.assertGreater(len(refs[0]._materials),1)
        self.assertNotIn('raw_json',refs[0]._references[0])

    def test_old_unavailable_completion_heals_only_by_explicit_current_cas_reconciliation(self):
        case,_=self.case(json.dumps([{'role':'user','content':'original exact text'}]),unavailable=True)
        value=case.reader.snapshot('ses_epoch')
        self.assertEqual(value['gaps'],[])
        self.assertEqual(len(value['coverage_reconciliations']),2)
        self.assertTrue(all(item['original_failure_retained'] for item in value['coverage_reconciliations']))
