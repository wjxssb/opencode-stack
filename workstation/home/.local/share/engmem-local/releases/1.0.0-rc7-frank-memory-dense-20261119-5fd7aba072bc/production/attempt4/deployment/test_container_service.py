import copy
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import json

SPEC=importlib.util.spec_from_file_location('owned_lifecycle',Path(__file__).with_name('container_service.py'))
TOOL=importlib.util.module_from_spec(SPEC);SPEC.loader.exec_module(TOOL)


class ContainerLifecycleGuards(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.jobs=self.root/'jobs.db'
        import sqlite3
        with sqlite3.connect(self.jobs) as db:db.executescript('CREATE TABLE jobs(status TEXT);CREATE TABLE calls(status TEXT);')
        self.source={'Id':'a'*64,'Name':'/owned-memory-pg','Image':'sha256:'+'b'*64,'State':{'Running':True},
            'Config':{'Image':'sha256:'+'b'*64,'Labels':{'engmem.owner':'production-7'},'Env':['PRIVATE_PASSWORD=in-memory-only']},
            'HostConfig':{'RestartPolicy':{'Name':'no'},'PortBindings':{}},'Mounts':[{'Type':'bind','Source':str(self.root),'Destination':'/data','RW':True}],
            'NetworkSettings':{'Networks':{'memory-internal':{'NetworkID':'n'*64,'IPAddress':'172.30.81.2','IPAMConfig':{'IPv4Address':'172.30.81.2'}}}}}
        self.spec={'kind':'hindsight-pg','owner_labels':{'engmem.owner':'production-7'},'job_ledger_path':str(self.jobs)}

    def tearDown(self):self.tmp.cleanup()

    def test_adoption_captures_identity_without_secret_values(self):
        d=TOOL.descriptor(self.source,self.spec);TOOL.verify(self.source,d)
        self.assertNotIn('PRIVATE_PASSWORD',json.dumps(d));self.assertNotIn('in-memory-only',json.dumps(d))

    def test_public_ports_mutable_images_wrong_owner_and_second_restart_owner_rejected(self):
        for path,value in [(('Config','Image'),'image:latest'),(('Config','Labels','engmem.owner'),'other'),
                           (('HostConfig','RestartPolicy','Name'),'always'),(('HostConfig','PortBindings'),{'8888/tcp':[{'HostIp':'0.0.0.0','HostPort':'8888'}]})]:
            s=copy.deepcopy(self.source);n=s
            for k in path[:-1]:n=n[k]
            n[path[-1]]=value
            with self.subTest(path=path),self.assertRaises(ValueError):TOOL.descriptor(s,self.spec)

    def test_config_mount_network_and_cid_drift_rejected(self):
        d=TOOL.descriptor(self.source,self.spec)
        variants=[]
        for p,v in [(('Id',),'c'*64),(('Image',),'sha256:'+'c'*64),(('Config','Env'),['changed'])]:
            s=copy.deepcopy(self.source);n=s
            for k in p[:-1]:n=n[k]
            n[p[-1]]=v;variants.append(s)
        s=copy.deepcopy(self.source);s['Mounts'][0]['RW']=False;variants.append(s)
        s=copy.deepcopy(self.source);s['NetworkSettings']['Networks']['memory-internal']['IPAddress']='172.30.81.9';variants.append(s)
        for s in variants:
            with self.assertRaises(ValueError):TOOL.verify(s,d)

    def test_readonly_model_mount_requires_and_rechecks_complete_artifact_tree(self):
        model=self.root/'model';model.mkdir();(model/'weights.bin').write_bytes(b'qualified weights')
        self.source['Mounts'].append({'Type':'bind','Source':str(model),'Destination':'/models','RW':False})
        with self.assertRaisesRegex(ValueError,'artifact_inventory'):TOOL.descriptor(self.source,self.spec)
        self.spec['immutable_trees']=[str(model)];d=TOOL.descriptor(self.source,self.spec);TOOL.verify(self.source,d)
        (model/'weights.bin').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'immutable_tree'):TOOL.verify(self.source,d)

    def test_unexecuted_stop_and_active_job_never_mutate_container(self):
        d=TOOL.descriptor(self.source,self.spec);p=self.root/'descriptor.json';p.write_text(json.dumps(d));p.chmod(0o600)
        with patch.object(TOOL,'inspect',return_value=self.source),patch.object(TOOL,'docker') as mutate:
            result=TOOL.action(p,TOOL.sha(p),'stop',False);self.assertFalse(result['changed']);mutate.assert_not_called()
            import sqlite3
            with sqlite3.connect(self.jobs) as db:db.execute("INSERT INTO jobs VALUES('ACTIVE')")
            with self.assertRaisesRegex(ValueError,'quiescent'):TOOL.action(p,TOOL.sha(p),'stop',True)
            mutate.assert_not_called()

    def test_created_stopped_container_binds_real_internal_network_before_first_start(self):
        source=copy.deepcopy(self.source);source['State']['Running']=False
        net=source['NetworkSettings']['Networks']['memory-internal'];net.update(NetworkID='',IPAddress='')
        network={'Id':'d'*64,'Internal':True}
        with patch.object(TOOL,'inspect_network',return_value=network):
            d=TOOL.descriptor(source,self.spec);TOOL.verify(source,d)
            running=copy.deepcopy(source);running['State']['Running']=True
            running['NetworkSettings']['Networks']['memory-internal'].update(NetworkID=network['Id'],IPAddress='172.30.81.2')
            TOOL.verify(running,d)
        with patch.object(TOOL,'inspect_network',return_value={**network,'Id':'e'*64}):
            with self.assertRaisesRegex(ValueError,'generation'):TOOL.verify(source,d)
        with patch.object(TOOL,'inspect_network',return_value={**network,'Internal':False}):
            with self.assertRaisesRegex(ValueError,'internal'):TOOL.descriptor(source,self.spec)

    def test_first_start_oom_kill_disable_normalization_only(self):
        # Actual Docker: created reports OomKillDisable=false, first start null.
        created=copy.deepcopy(self.source);created['HostConfig']['OomKillDisable']=False
        d=TOOL.descriptor(created,self.spec)
        started=copy.deepcopy(created);started['HostConfig']['OomKillDisable']=None
        TOOL.verify(started,d)
        absent=copy.deepcopy(created);del absent['HostConfig']['OomKillDisable']
        TOOL.verify(absent,d)
        for key,value in [('OomKillDisable',True),('Memory',1<<30),('NetworkMode','host')]:
            changed=copy.deepcopy(started);changed['HostConfig'][key]=value
            with self.subTest(key=key),self.assertRaisesRegex(ValueError,'container_identity_or_configuration_changed'):TOOL.verify(changed,d)


if __name__=='__main__':unittest.main()
