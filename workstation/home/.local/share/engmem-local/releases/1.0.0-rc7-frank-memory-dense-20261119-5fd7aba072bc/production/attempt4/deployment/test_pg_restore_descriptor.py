"""Reject generic recovery identity drift before any real Docker/model action."""
import importlib.util
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest

SPEC=importlib.util.spec_from_file_location('pg_restore_descriptor',Path(__file__).resolve().parents[1]/'hindsight/restore_drill.py')
TOOL=importlib.util.module_from_spec(SPEC);SPEC.loader.exec_module(TOOL)
READBACK_SPEC=importlib.util.spec_from_file_location('pg_bundle_readback',Path(__file__).resolve().parents[3]/'production/tools/restore_postgres_bundle.py')
READBACK=importlib.util.module_from_spec(READBACK_SPEC);READBACK_SPEC.loader.exec_module(READBACK)


class RestoreDescriptorTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.bundle=Path(self.tmp.name)/'bundle';self.bundle.mkdir()
        self.cfg={'hindsight':{'postgres_container':'engmem-production-pg','postgres_user':'memory_prod','postgres_database':'memory_prod'},
            'llm_gate':{'job_ledger_path':'/private/existing/jobs.db','job_ledger_root':'/private/existing'},
            'full_recovery':{'postgres_image':TOOL.PG,'postgres_image_sha256':'sha256:'+'b'*64,
                             'postgres_owner_labels':{'engmem.owner':'production-epoch-7','engmem.component':'hindsight-pg'}}}
        (self.bundle/'hindsight.dump').write_bytes(b'fixture opaque dump bytes')
        self.receipt={'components':{'hindsight_postgres':{'container_id':'a'*64,'image_sha256':'sha256:'+'b'*64,
            'dump_sha256':TOOL.snapshot_tool.sha(self.bundle/'hindsight.dump'),'row_fingerprints':{}}}}
        self.write()

    def tearDown(self):self.tmp.cleanup()

    def write(self):
        (self.bundle/'configuration.json').write_text(json.dumps(self.cfg))
        (self.bundle/'receipt.json').write_text(json.dumps(self.receipt))
        names=['configuration.json','hindsight.dump']
        (self.bundle/'private-manifest.json').write_text(json.dumps({'files':{n:TOOL.snapshot_tool.sha(self.bundle/n) for n in names}}))

    def source(self):return {'Id':'a'*64,'Name':'/engmem-production-pg','Image':'sha256:'+'b'*64,
        'State':{'Running':True},'Config':{'Image':TOOL.PG,'Labels':dict(self.cfg['full_recovery']['postgres_owner_labels'])}}

    def test_generic_bundle_uses_original_database_jobs_image_and_labels(self):
        d=TOOL.bundle_descriptor(self.bundle)
        self.assertEqual((d['user'],d['database']),('memory_prod','memory_prod'))
        self.assertEqual(d['configuration']['llm_gate']['job_ledger_path'],'/private/existing/jobs.db')
        TOOL.require_source(self.source(),d)

    def test_owner_label_required_for_generic_bundle(self):
        self.cfg['full_recovery'].pop('postgres_owner_labels');self.write()
        with self.assertRaisesRegex(ValueError,'owner_labels'):TOOL.bundle_descriptor(self.bundle)

    def test_mutable_image_name_and_identifier_injection_rejected(self):
        self.cfg['full_recovery']['postgres_image']='pgvector/pgvector:latest';self.write()
        with self.assertRaises(ValueError):TOOL.bundle_descriptor(self.bundle)
        self.cfg['full_recovery']['postgres_image']=TOOL.PG
        self.cfg['hindsight']['postgres_database']='prod\nPOSTGRES_PASSWORD=oops';self.write()
        with self.assertRaisesRegex(ValueError,'identifier'):TOOL.bundle_descriptor(self.bundle)

    def test_exact_container_image_labels_name_and_running_required(self):
        d=TOOL.bundle_descriptor(self.bundle)
        for path,value in [(('Id',),'c'*64),(('Image',),'sha256:'+'c'*64),(('Name',),'/other'),
                           (('State','Running'),False),(('Config','Labels','engmem.owner'),'other')]:
            source=self.source();node=source
            for key in path[:-1]:node=node[key]
            node[path[-1]]=value
            with self.subTest(path=path),self.assertRaisesRegex(ValueError,'identity'):TOOL.require_source(source,d)

    def test_tamper_and_unexpected_file_rejected_before_descriptor(self):
        (self.bundle/'hindsight.dump').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'changed'):TOOL.bundle_descriptor(self.bundle)
        self.write();(self.bundle/'other.txt').write_text('unexpected')
        with self.assertRaisesRegex(ValueError,'unexpected'):TOOL.bundle_descriptor(self.bundle)


class DocumentReadbackSchemaTests(unittest.TestCase):
    """Real canonical SQLite; PG transport is a guard fixture, never actual PG."""
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.bundle=Path(self.tmp.name)
        self.metadata={'payload_hash':'a'*64,'trust_epoch_id':'memepoch_production_fixture',
                       'revision':'owner-revision','scope':{'account':'frank@local'},'tags':['native']}
        with sqlite3.connect(self.bundle/'canonical.db') as db:
            db.execute('CREATE TABLE deliveries (document_id TEXT,payload_hash TEXT,body_json TEXT,receipt_json TEXT,action TEXT,state TEXT)')
            db.execute('INSERT INTO deliveries VALUES (?,?,?,?,?,?)',('doc-current','a'*64,
                json.dumps({'metadata':self.metadata}),json.dumps({'bank_id':'engmem-prod-bank'}),'retain','acked'))
        self.commands=[]
        def command(argv,**kwargs):
            self.commands.append((argv,kwargs))
            encoded={k:v if isinstance(v,str) else json.dumps(v,sort_keys=True,separators=(',',':'),ensure_ascii=False)
                     for k,v in self.metadata.items()}
            return SimpleNamespace(stdout=json.dumps([{'bank_id':'engmem-prod-bank','id':'doc-current','metadata':encoded}]))
        self.driver=SimpleNamespace(command=command)
        self.descriptor={'user':'engmem_prod','database':'engmem_prod',
                         'postgres':{'row_fingerprints':{'public.documents':{'rows':1},'public.memory_units':{'rows':2}}}}

    def tearDown(self):self.tmp.cleanup()

    def readback(self):return READBACK.document_readback(self.driver,'new-isolated-fixture-container',self.descriptor,self.bundle)

    def test_production_database_and_sql_schema_are_independently_bound(self):
        result=self.readback()
        self.assertEqual((result['database'],result['schema']),('engmem_prod','public'))
        self.assertEqual(result['acknowledged_documents_checked'],1)
        argv,kwargs=self.commands[0]
        self.assertEqual(argv[argv.index('-d')+1],'engmem_prod')
        self.assertIn('FROM "public".documents;',kwargs['input'])
        self.assertNotIn('"engmem_prod".documents',kwargs['input'])

    def test_historical_same_name_schema_is_still_derived_from_fingerprints(self):
        self.descriptor.update(user='attempt4',database='attempt4')
        self.descriptor['postgres']['row_fingerprints']={'attempt4.documents':{'rows':1}}
        result=self.readback();self.assertEqual((result['database'],result['schema']),('attempt4','attempt4'))
        self.assertIn('FROM "attempt4".documents;',self.commands[0][1]['input'])

    def test_missing_or_ambiguous_schema_rejected_before_pg_command(self):
        for fingerprints in (None,{}, {'public.other':{}}, {'public.documents':{},'history.documents':{}}):
            self.descriptor['postgres']['row_fingerprints']=fingerprints
            with self.subTest(fingerprints=fingerprints),self.assertRaises(ValueError):self.readback()
            self.assertEqual(self.commands,[])

    def test_injected_or_noncanonical_schema_rejected_before_pg_command(self):
        for table in ('public";DROP SCHEMA private;--.documents','public.more.documents','9public.documents','.documents',None):
            self.descriptor['postgres']['row_fingerprints']={table:{}}
            with self.subTest(table=table),self.assertRaisesRegex(ValueError,'identifier'):self.readback()
            self.assertEqual(self.commands,[])


if __name__=='__main__':unittest.main()
