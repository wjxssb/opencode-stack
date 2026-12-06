import copy,json,tempfile,unittest
from pathlib import Path
import research_evidence as gate
class EvidenceTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.base=Path(self.tmp.name)
  names=['DeepSeek V4.1 Flash','Kimi K3.1 Pro','Step 5 Preview','Qwen3.8 27B']
  path=self.base/'capture.json';path.write_text(json.dumps([{'model_name_raw':n,'value_raw':str(70+i)} for i,n in enumerate(names)]))
  src={'source_id':'frozen','url':'https://example.com/ranking','publisher':'Frozen fixture','page_title':'Controlled ranking','observed_at':'2026-10-28T00:00:00Z','data_date':'undated','path':'capture.json','sha256':gate.digest(path),'artifact_id':'art_fixture','population':{'records':4}}
  self.data={'schema':'research-evidence/v1','sources':[src],'entities':[],'rows':[],'coverage':[{'dimension':d,'status':'partial','reason':'Frozen test; not current online truth'} for d in gate.DIMENSIONS]}
  for i,(n,v) in enumerate(zip(names,['V4.1 Flash','K3.1 Pro','5 Preview','Qwen3.8 27B'])):
   self.data['entities'].append({'model_id':str(i),'version':v,'vendor':n.split()[0],'family':'fixture','source_id':'frozen','raw_names':[n]})
   self.data['rows'].append({'id':'r'+str(i),'dimension':'static_capability','source_id':'frozen','source_url':src['url'],'publisher':src['publisher'],'page_title':src['page_title'],'observed_at':src['observed_at'],'source_data_date':'undated','metric_name':'score','metric_definition':'controlled fixture only','unit':'points','value_raw':str(70+i),'value_normalized':70+i,'model_name_raw':n,'model_id':str(i),'version':v,'identity_status':'exact_version','extraction_method':'dom','selector_or_json_path':'/'+str(i),'evidence_artifact_id':'art_fixture','status':'verified'})
 def tearDown(self):self.tmp.cleanup()
 def codes(self,data=None):return {x['code'] for x in gate.validate(data or self.data,self.base)['errors']}
 def test_valid_rows_and_report_keep_gaps(self):
  self.assertEqual(self.codes(),set());report=gate.render(self.data,self.base)
  for d in gate.DIMENSIONS:self.assertIn(d,report)
  self.assertIn('undated',report)
 def test_original_text_completeness_claim_is_not_transcription_coverage(self):
  for line in ['文本层全部可机读数值论断（23 条）已逐条转写为证据行',
               '无法核验图片；已把文本层中全部可机读的数值论断逐条转写（23 行）',
               'all machine-readable numeric claims were covered']:
   with self.subTest(line=line):
    result=gate.check_prose(line,self.data)
    self.assertIn('PROSE_SOURCE_COMPLETENESS_REQUIRES_REVIEW',{f['code'] for f in result['findings']})
    self.assertEqual(result['status'],'REFUSED')
  for line in ['未全部数值已覆盖', 'not all numeric claims were covered',
               '文本层仅整理了部分数值论断，全文完整性未核验']:
   with self.subTest(line=line):
    self.assertNotIn('PROSE_SOURCE_COMPLETENESS_REQUIRES_REVIEW',
                     {f['code'] for f in gate.check_prose(line,self.data)['findings']})
 def test_global_userns_cause_requires_host_and_binary_policy_review(self):
  line='本机隔离浏览器因宿主禁用非特权用户命名空间无法启动'
  result=gate.check_prose(line,self.data)
  self.assertEqual(result['status'],'REFUSED')
  self.assertIn('PROSE_GLOBAL_USERNS_CAUSE_REQUIRES_REVIEW',{f['code'] for f in result['findings']})
  line='宿主并未禁用非特权用户命名空间；可执行文件的策略仍需核验'
  self.assertNotIn('PROSE_GLOBAL_USERNS_CAUSE_REQUIRES_REVIEW',
                   {f['code'] for f in gate.check_prose(line,self.data)['findings']})
 def test_four_historical_name_mutations(self):
  for i,bad in enumerate(['DeepSeek V4.7 Flash','Kimi K3 Pro','Step 3.5','Qwen3.8 72B']):
   with self.subTest(bad=bad):
    d=copy.deepcopy(self.data);d['rows'][i]['model_name_raw']=bad;self.assertIn('RAW_MODEL_MISMATCH',self.codes(d));self.assertIn('MODEL_VERSION_MISMATCH',self.codes(d))
 def test_alias_cannot_relabel_another_version(self):
  self.data['rows'][0]['version']='V4.7 Flash';self.data['entities'][0]['version']='V4.7 Flash';self.assertIn('VERSION_NOT_IN_RAW_NAME',self.codes())
 def test_row_column_mapping_and_changed_source(self):
  self.data['rows'][0]['selector_or_json_path']='/1';self.assertIn('RAW_MODEL_MISMATCH',self.codes());self.assertIn('RAW_VALUE_MISMATCH',self.codes())
  (self.base/'capture.json').write_text('[]');self.assertIn('SOURCE_CAPTURE_INVALID',self.codes())
 def test_units_dates_urls_normalization(self):
  for key,bad,code in [('source_url','https://another.example','SOURCE_URL_MISMATCH'),('source_data_date','2026-10-28','DATA_DATE_MISMATCH'),('value_normalized',100,'NORMALIZATION_MISMATCH')]:
   d=copy.deepcopy(self.data);d['rows'][0][key]=bad;self.assertIn(code,self.codes(d))
 def test_preview_parameter_family_aliases_are_not_collapsed(self):
  for status in ['family_only','ambiguous_alias']:
   d=copy.deepcopy(self.data);d['rows'][2]['identity_status']=status;self.assertIn('IDENTITY_UNRESOLVED',self.codes(d))
  self.data['rows'][2]['version']='5';self.assertIn('MODEL_VERSION_MISMATCH',self.codes())
 def test_unverified_pixel_values_never_render(self):
  self.data['rows'][0]['extraction_method']='visual_unverified';self.assertIn('PIXEL_GUESS_NOT_VERIFIED',self.codes())
  self.data['rows'][0]['status']='visual_unverified';self.assertIn('exact numerical claim withheld',gate.render(self.data,self.base))
 def test_cross_chapter_mutation(self):
  row=self.data['rows'][0];claim={k:row[k] for k in ['model_id','version','source_data_date','metric_name','value_normalized','unit']};claim['evidence_id']=row['id'];self.data['claims']=[claim];self.assertEqual(self.codes(),set())
  claim['version']='V4.7';self.assertIn('CROSS_SECTION_CONFLICT',self.codes())
 def test_dimension_survives_blocked_cancelled_and_non_equivalent(self):
  self.data['coverage'].pop();self.assertIn('MISSING_COVERAGE_DIMENSION',self.codes())
  self.data['coverage'][0].update(status='not_equivalent');self.assertIn('ALTERNATIVE_EQUIVALENCE_REQUIRED',self.codes())
 def test_failed_route_cannot_be_retried(self):
  for failure in ['403','429','BLOCKED','NEEDS_USER','CANCELLED','PERMISSION_DENIED','PASSIVE_WAIT_EXHAUSTED']:
   d=copy.deepcopy(self.data);d['coverage'][0]['attempts']=[{'route_id':'one','result':'stopped','last_failure_class':failure},{'route_id':'one','result':'retried'}];self.assertIn('REPEATED_FAILED_ROUTE',self.codes(d))
 def test_success_requires_verified_rows(self):
  self.data['coverage'][1]['status']='success';self.assertIn('SUCCESS_WITHOUT_EVIDENCE',self.codes())
 def test_identity_cannot_drop_preview_size_or_version_tokens(self):
  for i,version in [(0,'Flash'),(2,'5'),(3,'Qwen3.8')]:
   d=copy.deepcopy(self.data);d['rows'][i]['version']=version;d['entities'][i]['version']=version
   self.assertIn('VERSION_QUALIFIER_LOSS',self.codes(d))
 def test_numeric_scales_preserve_raw_units(self):
  self.assertEqual(gate.number('29.6%'),gate.Decimal('29.6'));self.assertEqual(gate.number('37.3T'),gate.Decimal('37300000000000'))
  with self.assertRaises(ValueError):gate.number('approximately seventy')
 def test_capture_date_cannot_be_promoted_to_source_date(self):
  self.data['sources'][0]['data_date']='2026-10-28'
  for row in self.data['rows']:row['source_data_date']='2026-10-28'
  self.assertIn('DATA_DATE_EVIDENCE_REQUIRED',self.codes())
  self.assertEqual(gate.validate(self.data,self.base)['verified_rows'],0)
 def test_publisher_date_requires_retained_original_quote(self):
  p=self.base/'original.txt';p.write_text('Last updated 25 October 2026 — live leaderboard')
  source=self.data['sources'][0];source['data_date']='2026-10-25'
  self.data['sources'].append({'source_id':'original','data_date':'undated','path':'original.txt','sha256':gate.digest(p),'artifact_id':'art_original'})
  source['date_evidence']={'source_id':'original','quote':'Last updated 25 October 2026','value_raw':'25 October 2026','kind':'last_updated'}
  for row in self.data['rows']:row['source_data_date']='2026-10-25'
  self.assertEqual(self.codes(),set());self.assertIn('[last_updated]',gate.render(self.data,self.base))
  source['date_evidence']['quote']='Invented update 25 October 2026'
  self.assertIn('DATA_DATE_EVIDENCE_INVALID',self.codes())
  source['date_evidence']['quote']='Last updated 25 October 2026';source['data_date']='2026-10-28'
  self.assertIn('DATA_DATE_EVIDENCE_INVALID',self.codes())
  source['data_date']='2026-10-25';p.write_text('Updated')
  self.assertIn('DATA_DATE_EVIDENCE_INVALID',self.codes())
 def test_invalid_or_month_only_dates_are_not_inferred(self):
  for raw in ['2026-02-30','October 2026','2026/10']:
   with self.assertRaises(ValueError):gate.source_date(raw)
 def test_capture_population_must_account_for_every_record(self):
  # Retained real failure shape: lmarena capture held 100 rows, evidence used 19, no accounting.
  d=copy.deepcopy(self.data);d['sources'][0].pop('population');self.assertIn('POPULATION_DECLARATION_REQUIRED',self.codes(d))
  d['sources'][0]['population']={'records':99};self.assertIn('POPULATION_COUNT_MISMATCH',self.codes(d))
  d['sources'][0]['population']={'records':4,'excluded':[{'count':1,'reason':''}]};self.assertIn('POPULATION_EXCLUSION_INVALID',self.codes(d))
  d['sources'][0]['population']={'records':4};d['rows'].pop()
  self.assertIn('CAPTURE_ROWS_UNACCOUNTED',self.codes(d))
  d['sources'][0]['population']={'records':4,'excluded':[{'count':1,'reason':'row outside requested vendor scope'}]};self.assertEqual(self.codes(d),set())
 def test_partial_capture_declares_upstream_total(self):
  d=copy.deepcopy(self.data);payload={'num_rows_total':200,'partial':True,'rows':[{'model_name_raw':r['model_name_raw'],'value_raw':r['value_raw']} for r in self.data['rows']]}
  (self.base/'paged.json').write_text(json.dumps(payload))
  s=d['sources'][0];s['path']='paged.json';s['sha256']=gate.digest(self.base/'paged.json');s['population']={'records':4}
  for i,r in enumerate(d['rows']):r['selector_or_json_path']='/rows/'+str(i)
  self.assertIn('UPSTREAM_TOTAL_REQUIRED',self.codes(d))
  s['population']={'records':4,'upstream_total':200}
  self.assertIn('UPSTREAM_REASON_REQUIRED',self.codes(d))
  s['population']={'records':4,'upstream_total':200,'upstream_reason':'HF datasets page 1 only; later pages not captured'}
  self.assertEqual(self.codes(d),set())
 def test_unreferenced_capture_segment_requires_explicit_accounting(self):
  d=copy.deepcopy(self.data)
  payload={'rows':[{'model_name_raw':r['model_name_raw'],'value_raw':r['value_raw']} for r in d['rows']],
           'extra_segment':[{'model_name_raw':'unaccounted','value_raw':'999'}]}
  path=self.base/'multisegment.json';path.write_text(json.dumps(payload))
  s=d['sources'][0];s['path']=path.name;s['sha256']=gate.digest(path)
  for i,r in enumerate(d['rows']):r['selector_or_json_path']='/rows/'+str(i)
  self.assertIn('POPULATION_SEGMENTS_REQUIRED',self.codes(d))
  s['population']={'segments':{'rows':{'records':4},'extra_segment':{'records':1}}}
  self.assertIn('CAPTURE_ROWS_UNACCOUNTED',self.codes(d))
  s['population']['segments']['extra_segment']['excluded']=[{'count':1,'reason':'outside fixture scope'}]
  self.assertEqual(self.codes(d),set())
 def _cost_fixture(self):
  # Real GLM failure values: AA task-cost rows from the retained unaccepted report.
  d=copy.deepcopy(self.data)
  costs=[('r-aacost-03','DeepSeek V4.1 Flash 1017','$0.60',0.6),('r-aacost-04','GLM-5.3 (max)','$5.01',5.01),('r-aacost-05','MiMo-V2.6-Pro','$0.26',0.26)]
  cpath=self.base/'costs.json';cpath.write_text(json.dumps([{'model_name_raw':n,'value_raw':v} for _,n,v,_ in costs]))
  csrc={'source_id':'aacost','url':'https://example.com/aa','publisher':'AA','page_title':'AA cost','observed_at':'2026-10-28T00:00:00Z','data_date':'undated','path':'costs.json','sha256':gate.digest(cpath),'artifact_id':'art_aacost','population':{'records':3}}
  d['sources'].append(csrc)
  for i,(rid,name,vraw,norm) in enumerate(costs):
   d['entities'].append({'model_id':rid,'version':name,'vendor':rid,'family':'f','source_id':'aacost','raw_names':[name]})
   d['rows'].append({'id':rid,'dimension':'cost_per_task','source_id':'aacost','source_url':csrc['url'],'publisher':csrc['publisher'],'page_title':csrc['page_title'],'observed_at':csrc['observed_at'],'source_data_date':'undated','metric_name':'AA II v5 task cost','metric_definition':'third-party benchmark task cost','unit':'USD','value_raw':vraw,'value_normalized':norm,'model_name_raw':name,'model_id':rid,'version':name,'identity_status':'exact_version','extraction_method':'dom','selector_or_json_path':'/'+str(i),'evidence_artifact_id':'art_aacost','status':'verified','task_definition':'full II v5 run','currency':'USD','price_date':'2026-10-28'})
  return d
 def test_derived_ratio_and_sum_recompute(self):
  d=self._cost_fixture()
  d['derived']=[{'id':'half-cost','kind':'ratio','operands':[{'row':'r-aacost-03'},{'row':'r-aacost-04'}],'stated':'0.5','approx':True,'statement':'DeepSeek costs about half of GLM-5.3'}]
  self.assertIn('DERIVED_VALUE_MISMATCH',self.codes(d))  # actual 0.6/5.01 = 0.12
  d['derived'][0]['stated']='0.12';self.assertEqual(self.codes(d),set())
  d['derived']=[{'id':'share-sum','kind':'sum','operands':[{'value':'20.1','unit':'percent','metric_name':'share'},{'value':'18.5','unit':'percent','metric_name':'share'}],'stated':'26.5'}]
  self.assertIn('DERIVED_VALUE_MISMATCH',self.codes(d))
  d['derived'][0]['stated']='38.6';self.assertEqual(self.codes(d),set())
  d['derived'][0]['operands'][1]={'value':'18.6','unit':'requests','metric_name':'share'}
  self.assertIn('DERIVED_CROSS_METRIC_REFUSED',self.codes(d))
  d['derived']=[{'id':'bad','kind':'ratio','operands':[{'row':'r-missing'},{'row':'r-aacost-04'}],'stated':'1'}]
  self.assertIn('DERIVED_ROW_UNVERIFIED',self.codes(d))
 def test_real_native_sum_error_cannot_hide_behind_valid_derived_claim(self):
  d=copy.deepcopy(self.data)
  d['derived']=[{'id':'total','kind':'sum','operands':[{'value':v,'unit':'count','metric_name':'fixture'} for v in ('2','4','12')],'stated':'18'}]
  for bad in ('sum([2,4,12]) = 6','sum([2,4,12]) = 6 (correct total 18)'):
   result=gate.check_prose(bad,d)
   self.assertEqual(result['status'],'REFUSED')
   self.assertIn('PROSE_SUM_EXPRESSION_MISMATCH',{x['code'] for x in result['findings']})
  self.assertEqual(gate.check_prose('sum([2,4,12]) = 18',d)['status'],'PASS')
  self.assertIn('PROSE_SUM_UNDECLARED',{x['code'] for x in gate.check_prose('sum([2,4,12]) = 6',{'rows':[],'derived':[]})['findings']})
  large='123456789012345678901234567890'
  line=f'sum([{large},1]) = 123456789012345678901234567891'
  result=gate.check_prose(line,{'rows':[],'derived':[]})
  self.assertNotIn('PROSE_SUM_EXPRESSION_MISMATCH',{x['code'] for x in result['findings']})
  too_large='1'*257
  result=gate.check_prose(f'sum([{too_large},1]) = 1',{'rows':[],'derived':[]})
  self.assertIn('PROSE_SUM_EXPRESSION_REQUIRES_REVIEW',{x['code'] for x in result['findings']})
 def test_derived_extremum_cannot_cherry_pick_or_lie(self):
  d=self._cost_fixture();d['rows']=[r for r in d['rows'] if r['id'].startswith('r-aacost')]
  d['derived']=[{'id':'cheapest','kind':'extremum','direction':'min','operands':[{'row':'r-aacost-03'},{'row':'r-aacost-04'}],'winner':'r-aacost-03'}]
  self.assertIn('EXTREMUM_SET_INCOMPLETE',self.codes(d))  # r-aacost-05 (0.26) omitted from the comparison set
  d['derived'][0]['operands'].append({'row':'r-aacost-05'});self.assertIn('EXTREMUM_WINNER_MISMATCH',self.codes(d))
  d['derived'][0]['winner']='r-aacost-05';self.assertEqual(self.codes(d),set())
 def test_prose_superlative_wording_variants_need_extremum(self):
  # Real V4.1 run wording: 居首/首位 must also be covered by a declared extremum.
  d=self._cost_fixture();d['rows']=[r for r in d['rows'] if r['id'].startswith('r-aacost')]
  d['derived']=[{'id':'top','kind':'extremum','direction':'max','operands':[{'row':'r-aacost-03'},{'row':'r-aacost-04'},{'row':'r-aacost-05'}],'winner':'r-aacost-04'}]
  self.assertEqual(self.codes(d),set())
  self.assertEqual(gate.check_prose('AA 任务成本最高的是 GLM-5.3 的 $5.01。',d)['status'],'PASS')
  self.assertEqual(gate.check_prose('AA 任务成本居首的是 GLM-5.3 的 $5.01。',d)['status'],'PASS')
  d['derived']=[];self.assertEqual(gate.check_prose('AA 任务成本居首的是 GLM-5.3 的 $5.01。',d)['status'],'REFUSED')
 def test_prose_gate_refuses_real_glm_failure_sentences(self):
  d=self._cost_fixture()
  boards=[('80.6','OpenCompass score'),('61.6','LiveBench score'),('34','Arena share')]
  for i,(v,m) in enumerate(boards):  # reuse the three score rows as cross-board values; prose scan does not re-validate captures
   r=d['rows'][i];r['value_raw']=v;r['value_normalized']=float(v);r['metric_name']=m
  d['derived']=[]
  sentences=[
   'DeepSeek 用约为 GLM-5.3 一半的 AA 任务成本拿到同等 II 分(0.60 vs 5.01)。',
   'DeepSeek 一家 26.5% ≈ Google 20.1% + OpenAI 18.5% 之和。',
   'Qwen3.8-Max 的跨榜波动(80.6 vs 61.6 vs 34)是全部对象中最大的。',
  ]
  result=gate.check_prose('\n'.join(sentences),d)
  self.assertEqual(result['status'],'REFUSED')
  codes={f['code'] for f in result['findings']}
  self.assertIn('PROSE_RATIO_UNDECLARED',codes);self.assertIn('PROSE_SUM_UNDECLARED',codes);self.assertIn('PROSE_CROSS_METRIC_SPREAD',codes)
  fixed='DeepSeek 的 AA 任务成本为 GLM-5.3 的约 12%(0.60 vs 5.01)。'
  d['derived']=[{'id':'ratio','kind':'ratio','operands':[{'row':'r-aacost-03'},{'row':'r-aacost-04'}],'stated':'0.12','approx':True}]
  self.assertEqual(gate.check_prose(fixed,d)['status'],'PASS')
 def test_prose_superlative_needs_declared_extremum(self):
  d=self._cost_fixture();d['rows']=[r for r in d['rows'] if r['id'].startswith('r-aacost')]
  d['derived']=[{'id':'cheapest','kind':'extremum','direction':'min','operands':[{'row':'r-aacost-03'},{'row':'r-aacost-04'},{'row':'r-aacost-05'}],'winner':'r-aacost-05'}]
  self.assertEqual(self.codes(d),set())
  line='全场最低 AA 任务成本是 MiMo-V2.6-Pro 的 $0.26。'
  self.assertEqual(gate.check_prose(line,d)['status'],'PASS')
  d['derived']=[];self.assertEqual(gate.check_prose(line,d)['status'],'REFUSED')
 def test_render_lists_derived_statements(self):
  d=self._cost_fixture();d['rows']=[r for r in d['rows'] if r['id'] in {'r-aacost-03','r-aacost-04'}]
  for s in d['sources']:
   if s['source_id']=='aacost':s['population']={'records':3,'excluded':[{'count':1,'reason':'fixture slot'}]}
   elif s['source_id']=='frozen':s['population']={'records':4,'excluded':[{'count':4,'reason':'score rows not used in this render test'}]}
  d['derived']=[{'id':'ratio','kind':'ratio','operands':[{'row':'r-aacost-03'},{'row':'r-aacost-04'}],'stated':'0.12','approx':True,'statement':'cost ratio'}]
  report=gate.render(d,self.base)
  self.assertIn('Verified derived statements',report);self.assertIn('check-prose',report)
 def test_field_level_coverage_accounting(self):
  d=copy.deepcopy(self.data)
  payload=[{'model_name_raw':r['model_name_raw'],'value_raw':r['value_raw'],'latency_ms':str(1000+i),'notes':None} for i,r in enumerate(d['rows'])]
  path=self.base/'fields.json';path.write_text(json.dumps(payload))
  s=d['sources'][0];s['path']=path.name;s['sha256']=gate.digest(path)
  self.assertIn('FIELD_UNACCOUNTED',self.codes(d))
  for r in d['rows']:r['field_exclusions']=[{'field':'latency_ms','reason':'latency outside the score claim scope'}]
  self.assertNotIn('FIELD_UNACCOUNTED',self.codes(d))
  result=gate.validate(d,self.base)
  self.assertTrue(any(x['kind']=='field_exclusion_reason' for x in result['needs_review']))
  self.assertIn('NEEDS_REVIEW',gate.render(d,self.base))
  d['rows'][0]['field_exclusions']=[{'field':'latency_ms'}]
  self.assertIn('FIELD_EXCLUSION_INVALID',self.codes(d))
 def test_rank_claim_recomputes_over_full_scope(self):
  d=self._cost_fixture()
  cost_rows=[r['id'] for r in d['rows'] if r['id'].startswith('r-aacost')]
  d['derived']=[{'id':'cheapest-rank','kind':'rank','direction':'lower_better','operands':[{'row':rid} for rid in cost_rows],'winner':'r-aacost-05','stated':1}]
  self.assertEqual(self.codes(d),set())
  d['derived'][0]['stated']=2;self.assertIn('RANK_MISMATCH',self.codes(d))
  d['derived'][0]['stated']=1;d['derived'][0]['operands']=[{'row':'r-aacost-03'},{'row':'r-aacost-05'}]
  self.assertIn('RANK_SET_INCOMPLETE',self.codes(d))
 def test_prose_rank_comparison_multiplier_wordings_need_claims(self):
  d=self._cost_fixture();d['rows']=[r for r in d['rows'] if r['id'].startswith('r-aacost')]
  d['derived']=[{'id':'cheapest-rank','kind':'rank','direction':'lower_better','operands':[{'row':'r-aacost-03'},{'row':'r-aacost-04'},{'row':'r-aacost-05'}],'winner':'r-aacost-05','stated':1},
   {'id':'cmp','kind':'comparison','direction':'lt','operands':[{'row':'r-aacost-03'},{'row':'r-aacost-04'}]},
   {'id':'ratio','kind':'ratio','operands':[{'row':'r-aacost-04'},{'row':'r-aacost-05'}],'stated':'19','approx':True}]
  self.assertEqual(self.codes(d),set())
  lines=['MiMo-V2.6-Pro 以 $0.26 排名第 1。','DeepSeek 的 $0.60 成本低于 GLM-5.3 的 $5.01。','GLM-5.3 的成本约是 MiMo 的 19 倍($5.01 vs $0.26)。']
  self.assertEqual(gate.check_prose('\n'.join(lines),d)['status'],'PASS')
  d['derived']=[];result=gate.check_prose('\n'.join(lines),d)
  self.assertEqual(result['status'],'REFUSED')
  codes={f['code'] for f in result['findings']}
  self.assertIn('PROSE_RANK_UNDECLARED',codes);self.assertIn('PROSE_COMPARISON_UNDECLARED',codes);self.assertIn('PROSE_MULTIPLIER_UNDECLARED',codes)
 def test_prose_direction_subject_and_source_completeness_mutations(self):
  d=self._cost_fixture();d['rows']=[r for r in d['rows'] if r['id'].startswith('r-aacost')]
  d['derived']=[{'id':'top','kind':'extremum','direction':'max','operands':[{'row':'r-aacost-03'},{'row':'r-aacost-04'},{'row':'r-aacost-05'}],'winner':'r-aacost-04'},
   {'id':'cmp','kind':'comparison','direction':'lt','operands':[{'row':'r-aacost-03'},{'row':'r-aacost-04'}]}]
  for line in ('AA 任务成本最低的是 GLM-5.3 的 $5.01。',
               'AA 任务成本最高的是 DeepSeek 的 $5.01。',
               'DeepSeek 的 $0.60 成本高于 GLM-5.3 的 $5.01。',
               'GLM-5.3 的 $0.60 成本低于 DeepSeek 的 $5.01。',
               '来源里的所有数值全部罗列，没有任何遗漏。'):
   self.assertEqual(gate.check_prose(line,d)['status'],'REFUSED',line)
  self.assertEqual(gate.check_prose('DeepSeek 的 $0.60 成本低于 GLM-5.3 的 $5.01。',d)['status'],'PASS')
  same=copy.deepcopy(d['rows'][1]);same['id']='variant';same['model_name_raw']='GLM-5.3 (turbo)';d['rows'].append(same)
  for line in ('DeepSeek V4.1 Flash 1017 的 $0.60 成本不低于 GLM-5.3 (max) 的 $5.01。',
               'DeepSeek V4.1 Flash 1017 的 $0.60 成本低于 GLM-5.3 (turbo) 的 $5.01。',
               'GLM-5.3 (max) 的 $5.01 不是最高。',
               'DeepSeek V4.1 Flash 1017 的 $10.60 成本低于 GLM-5.3 (max) 的 $5.01 和 $0.60。',
               'GLM-5.3 (max) 的 $5.01 垫底。'):
   self.assertEqual(gate.check_prose(line,d)['status'],'REFUSED',line)
 def test_prose_ambiguous_relations_require_review(self):
  rows=[{'id':'a','model_name_raw':'Alice','value_raw':'5','value_normalized':'5'},
        {'id':'b','model_name_raw':'Bob','value_raw':'9','value_normalized':'9'},
        {'id':'c','model_name_raw':'Carol','value_raw':'8','value_normalized':'8'}]
  d={'rows':rows,'derived':[{'kind':'extremum','direction':'max','winner':'b','operands':[{'row':'a'},{'row':'b'},{'row':'c'}]},
                            {'kind':'comparison','direction':'lt','operands':[{'row':'a'},{'row':'c'}]}]}
  for line in ('Alice 高于 Carol。', 'Carol 是最高。', 'Alice 5 与 Bob 都低于 Carol 8。',
               'Alice 5 低于 Carol 8 这个说法是假的。', 'Bob 9 最高是错误说法。',
               'Alice 5 低于 Carol 8，但是 Carol 8 低于 Alice 5。',
               'Alice 8（参考值 5）低于 Carol 5（参考值 8）。',
               'Bob 5 是最高分（参考值 9）。', 'Malice 5 低于 Carol 8。'):
   self.assertEqual(gate.check_prose(line,d)['status'],'REFUSED',line)
 def test_prose_unit_and_scope_echo(self):
  d=self._cost_fixture();d['rows']=[r for r in d['rows'] if r['id'].startswith('r-aacost')]
  self.assertIn('PROSE_UNIT_MISMATCH',{f['code'] for f in gate.check_prose('成本占比 0.60%',d)['findings']})
  d['derived']=[{'id':'ratio','kind':'ratio','operands':[{'row':'r-aacost-03'},{'row':'r-aacost-04'}],'stated':'0.12','approx':True}]
  self.assertEqual(gate.check_prose('DeepSeek 的 AA 任务成本为 GLM-5.3 的约 12%(0.60 vs 5.01)。',d)['status'],'PASS')
  self.assertEqual(gate.check_prose('成本 $5.01',d)['status'],'PASS')
  share=copy.deepcopy(d['rows'][1]);share['dimension']='usage_share';share['population_scope']='OpenRouter platform tokens, 2026-10';d['rows'].append(share)
  self.assertIn('PROSE_SCOPE_OVERREACH',{f['code'] for f in gate.check_prose('该模型的 5.01 调用构成全球市场份额。',d)['findings']})
 def test_check_links_three_independent_paths(self):
  d=self._cost_fixture()
  (self.base/'linked.json').write_text('[]')
  report=('# R\n- local ok: [linked.json](linked.json)\n- local missing: [gone](missing.json)\n'
   '- local hash: [linked.json sha256:{h}](linked.json)\n'
   '- declared remote: [AA](https://example.com/aa)\n- undeclared remote: [x](https://example.org/other)\n').format(h=gate.digest(self.base/'linked.json'))
  original_fetch=gate.fetch_remote
  try:
   gate.fetch_remote=lambda url: 200
   result=gate.check_links(report,d,self.base)
   self.assertEqual(result['local_links_checked'],3);self.assertEqual(result['remote_links_checked'],2);self.assertEqual(result['fact_source_links'],1)
   codes={f['code'] for f in result['findings']}
   self.assertEqual(codes,{'LINK_SOURCE_UNDECLARED','LOCAL_LINK_MISSING'})
   gate.fetch_remote=lambda url: (_ for _ in ()).throw(OSError('refused'))
   result=gate.check_links(report,d,self.base)
   self.assertIn('REMOTE_LINK_UNREACHABLE',{f['code'] for f in result['findings']})
  finally:
   gate.fetch_remote=original_fetch
  result=gate.check_links(report,d,self.base,perform_remote=False)
  self.assertEqual(result['remote_checks'],'NOT_PERFORMED (offline mode)')
  bad=report.replace(gate.digest(self.base/'linked.json'),'0'*64)
  self.assertIn('LOCAL_LINK_HASH_MISMATCH',{f['code'] for f in gate.check_links(bad,d,self.base,perform_remote=False)['findings']})
 def quote_fixture(self):
  p=self.base/'capture.json';records=json.loads(p.read_text());records[0]['publisher_quote']='DeepSeek V4.1 Flash scored 70.';p.write_text(json.dumps(records))
  self.data['sources'][0]['sha256']=gate.digest(p)
  self.data['rows'][0]['fields_used']=['model_name_raw','value_raw','publisher_quote']
  original=self.base/'original.txt';original.write_text('Publisher table\nDeepSeek V4.1 Flash scored 70.\nEnd')
  self.data['sources'].append({'source_id':'original','path':'original.txt','sha256':gate.digest(original),'artifact_id':'art_original','data_date':'undated'})
  return self.data['rows'][0]
 def test_publisher_quote_requires_original_not_transcription(self):
  row=self.quote_fixture();self.assertIn('PUBLISHER_QUOTE_EVIDENCE_REQUIRED',self.codes())
  self.assertEqual(gate.validate(self.data,self.base)['verified_rows'],0)
  row['quote_evidence']={'source_id':'original'};self.assertEqual(self.codes(),set())
 def test_publisher_quote_rejects_paraphrase_and_whitespace_rewrite(self):
  row=self.quote_fixture();row['quote_evidence']={'source_id':'original'}
  for text in ['DeepSeek V4.1 Flash got 70.','DeepSeek V4.1 Flash scored\n70.']:
   (self.base/'original.txt').write_text(text);self.data['sources'][1]['sha256']=gate.digest(self.base/'original.txt')
   self.assertIn('PUBLISHER_QUOTE_NOT_IN_ORIGINAL',self.codes())
 def test_publisher_quote_checks_original_hash_even_when_undated(self):
  row=self.quote_fixture();row['quote_evidence']={'source_id':'original'}
  (self.base/'original.txt').write_text('changed')
  self.assertIn('PUBLISHER_QUOTE_SOURCE_INVALID',self.codes())
 def test_publisher_quote_rejects_self_reference_and_path_alias(self):
  row=self.quote_fixture();row['quote_evidence']={'source_id':'frozen'}
  self.assertIn('PUBLISHER_QUOTE_SELF_REFERENCE',self.codes())
  original=self.data['sources'][1];original.update(path='./capture.json',sha256=self.data['sources'][0]['sha256'])
  row['quote_evidence']={'source_id':'original'};self.assertIn('PUBLISHER_QUOTE_SELF_REFERENCE',self.codes())
 def test_publisher_quote_requires_resolvable_original(self):
  row=self.quote_fixture();row['quote_evidence']={'source_id':'missing'}
  self.assertIn('PUBLISHER_QUOTE_SOURCE_INVALID',self.codes())
 def test_original_quote_does_not_certify_full_publisher_coverage(self):
  row=self.quote_fixture();row['quote_evidence']={'source_id':'original'}
  result=gate.validate(self.data,self.base)
  self.assertEqual(result['errors'],[])
  self.assertTrue(any(c['status']=='partial' for c in self.data['coverage']))
if __name__=='__main__':unittest.main()
