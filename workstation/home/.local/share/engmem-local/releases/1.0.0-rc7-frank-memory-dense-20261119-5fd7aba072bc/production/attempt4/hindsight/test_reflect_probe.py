import copy
import importlib.util
from pathlib import Path
import unittest

spec=importlib.util.spec_from_file_location('probe',Path(__file__).with_name('reflect_probe.py'))
probe=importlib.util.module_from_spec(spec);spec.loader.exec_module(probe)


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.response={'text':'The native shell failed with exit 75; the user target port is 8765.',
            'based_on':{'memories':[{'id':'memory1','document_id':'doc1'}]},
            'trace':{'tool_calls':[{'tool':'recall'}],'llm_calls':[{},{}]}}
        self.job={'status':'COMPLETED','rounds':1,'calls':2}
        self.events=[{'status':'completed','finish':['tool_calls']},{'status':'completed','finish':['stop']}]
    def result(self):return probe.validate_response(self.response,self.job,self.events,{'memory1'},{'memory1'},'doc1',True)['status']
    def test_finite_gold_with_source_accounting(self):self.assertEqual(self.result(),'PASS')
    def test_prose_without_sources_fails(self):self.response['based_on']['memories']=[];self.assertEqual(self.result(),'FAIL')
    def test_wrong_source_id_fails(self):self.response['based_on']['memories'][0]['id']='foreign';self.assertEqual(self.result(),'FAIL')
    def test_wrong_document_fails(self):self.response['based_on']['memories'][0]['document_id']='foreign';self.assertEqual(self.result(),'FAIL')
    def test_unsettled_budget_fails(self):self.job['status']='AMBIGUOUS';self.assertEqual(self.result(),'FAIL')
    def test_unverified_finish_fails(self):self.events[-1]['finish']=['length'];self.assertEqual(self.result(),'FAIL')
    def test_prose_success_without_failure_fails(self):self.response['text']='75 and 8765, success';self.assertEqual(self.result(),'FAIL')
    def test_negative_control_abstention_and_hallucination(self):
        r={'text':'No retrieved evidence supports an answer.','based_on':{},'trace':{'llm_calls':[{}]}}
        j={**self.job,'calls':1};e=self.events[:1]
        self.assertEqual(probe.validate_response(r,j,e,{'memory1'},{'memory1'},'doc1',False)['status'],'PASS')
        r['text']='75 and 8765'
        self.assertEqual(probe.validate_response(r,j,e,{'memory1'},{'memory1'},'doc1',False)['status'],'FAIL')


if __name__=='__main__':unittest.main()
