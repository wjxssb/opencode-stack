"""Read-only research evidence validation and deterministic report rendering.

Uses ordinary source artifacts and the existing Workspace Ledger when requested.
No database, network, permission changes, publication or model-name registry.
"""
import argparse
import csv
from decimal import Decimal, InvalidOperation, localcontext
from datetime import datetime
import hashlib
import io
import json
from pathlib import Path
import re
import sys
import subprocess
from urllib.parse import urlparse

REQUIRED = ('source_id source_url publisher page_title observed_at source_data_date metric_name metric_definition unit value_raw value_normalized model_name_raw model_id version extraction_method selector_or_json_path evidence_artifact_id status').split()
METHODS = {'json', 'csv', 'dom', 'aria', 'verified_visual', 'visual_unverified'}
COVERAGE = {'success', 'partial', 'blocked', 'unavailable', 'not_equivalent'}
VERIFIED = {'verified', 'verified_visual'}
DIMENSIONS = ('static_capability', 'human_preference', 'usage_share', 'cost_per_task', 'chinese_capability')

def source_date(raw):
    """Parse a preserved publisher date, never the observation timestamp."""
    raw = str(raw).strip()
    try: return datetime.fromisoformat(raw.replace('Z', '+00:00')).date().isoformat()
    except ValueError: pass
    for fmt in ('%Y/%m/%d', '%Y.%m.%d', '%Y年%m月%d日', '%d %B %Y', '%B %d, %Y', '%b %d, %Y'):
        try: return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError: pass
    raise ValueError('Unsupported publisher date; retain undated, never infer a day')

def date_errors(sources, base, check_files):
    errors = []
    for source in sources.values():
        date = source.get('data_date')
        if date == 'undated': continue
        evidence = source.get('date_evidence', {})
        origin = sources.get(evidence.get('source_id'))
        if not origin or evidence.get('kind') not in ('published', 'last_updated', 'evaluation', 'as_of'):
            errors.append({'code':'DATA_DATE_EVIDENCE_REQUIRED','source_id':source.get('source_id')}); continue
        try:
            quote, raw = evidence['quote'], evidence['value_raw']
            if not isinstance(quote,str) or not 0 < len(quote) <= 500 or not isinstance(raw,str) or raw not in quote or source_date(raw) != date:
                raise ValueError('Date quote/raw/normalized value mismatch')
            if check_files:
                path = (base / origin['path']).resolve()
                if path.stat().st_size > 16 * 1024 * 1024 or digest(path) != origin['sha256']:
                    raise ValueError('Date evidence hash/size mismatch')
                if quote not in path.read_text(encoding='utf-8'):
                    raise ValueError('Publisher date quote absent from original capture')
        except (KeyError,ValueError,TypeError,OSError) as exc:
            errors.append({'code':'DATA_DATE_EVIDENCE_INVALID','source_id':source.get('source_id'),'detail':str(exc)})
    return errors

def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()

def capture_population_errors(source_map, rows, base, check_files):
    """Every captured record must be used or explicitly excluded; silent omission is not full data."""
    errors = []
    by_source = {}
    for row in rows: by_source.setdefault(row.get('source_id'), []).append(row)
    for sid, srows in by_source.items():
        source = source_map.get(sid)
        if not source: continue
        if {r.get('extraction_method') for r in srows} <= {'verified_visual'}: continue
        if not check_files: continue
        try:
            path = (base / source['path']).resolve()
            text = path.read_text(encoding='utf-8-sig')
            data = json.loads(text) if source.get('format') != 'csv' and path.suffix != '.csv' else None
            if data is None: data = list(csv.DictReader(text.splitlines()))
        except (OSError, ValueError) as exc:
            errors.append({'code': 'POPULATION_CAPTURE_INVALID', 'source_id': sid, 'detail': str(exc)}); continue
        upstream = data.get('num_rows_total') if isinstance(data, dict) else None
        partial = bool(data.get('partial')) if isinstance(data, dict) else False
        if isinstance(data, list):
            seg_records = {None: data}
        elif isinstance(data, dict):
            seg_records = {k: v for k, v in data.items() if isinstance(v, list)}
        else:
            errors.append({'code': 'POPULATION_CAPTURE_INVALID', 'source_id': sid, 'detail': 'capture is not a record list'}); continue
        used = {}
        for r in srows:
            parts = [p for p in str(r.get('selector_or_json_path', '')).lstrip('/').split('/') if p != '']
            if isinstance(data, dict) and len(parts) >= 2 and parts[0] in seg_records:
                seg, index = parts[0], parts[1]
            elif isinstance(data, dict) and len(parts) >= 2 and parts[0] == 'rows':
                seg, index = 'rows', parts[1]
            elif len(parts) == 1 and None in seg_records:
                seg, index = None, parts[0]
            else:
                seg, index = None, None
            try: used.setdefault(seg, set()).add(int(index))
            except (TypeError, ValueError): errors.append({'code': 'POPULATION_SELECTOR_INVALID', 'source_id': sid, 'detail': r.get('selector_or_json_path')})
        population = source.get('population')
        if not isinstance(population, dict):
            errors.append({'code': 'POPULATION_DECLARATION_REQUIRED', 'source_id': sid, 'detail': {str(k): len(v) for k, v in seg_records.items()}}); continue
        # A capture can contain multiple lists even when it has a `rows` list.
        # Require an explicit accounting for every list, including segments
        # that no evidence row references, instead of silently ignoring them.
        needed = set(seg_records)
        if len(needed) == 1 and population.get('records') is not None:
            entries = {next(iter(needed)): population}
        elif isinstance(population.get('segments'), dict) and set(population['segments']) == needed:
            entries = population['segments']
        else:
            errors.append({'code': 'POPULATION_SEGMENTS_REQUIRED', 'source_id': sid, 'detail': f'capture contains segments {sorted(map(str, needed))}; declare per-segment accounting'}); continue
        for seg, pop in entries.items():
            records = seg_records.get(seg)
            if not isinstance(records, list):
                errors.append({'code': 'POPULATION_CAPTURE_INVALID', 'source_id': sid, 'detail': f'segment {seg} is not a record list'}); continue
            used_count = len(used.get(seg, ()))
            if not isinstance(pop.get('records'), int) or pop['records'] != len(records):
                errors.append({'code': 'POPULATION_COUNT_MISMATCH', 'source_id': sid, 'detail': f'declared {pop.get("records")}, capture holds {len(records)} in {seg}'})
            accounted = used_count
            for ex in pop.get('excluded', []):
                if not isinstance(ex, dict) or not isinstance(ex.get('count'), int) or ex['count'] < 0 or not str(ex.get('reason', '')).strip():
                    errors.append({'code': 'POPULATION_EXCLUSION_INVALID', 'source_id': sid}); continue
                accounted += ex['count']
            if accounted != len(records):
                errors.append({'code': 'CAPTURE_ROWS_UNACCOUNTED', 'source_id': sid, 'detail': f'{used_count} used + {accounted - used_count} excluded != {len(records)} captured records in {seg}'})
            if (isinstance(upstream, int) and upstream > len(records)) or partial:
                if pop.get('upstream_total') != upstream:
                    errors.append({'code': 'UPSTREAM_TOTAL_REQUIRED', 'source_id': sid, 'detail': f'capture is partial (rows {len(records)}, upstream {upstream}); declare upstream_total and the reason'})
                elif isinstance(upstream, int) and upstream > len(records) and not str(pop.get('upstream_reason', '')).strip():
                    errors.append({'code': 'UPSTREAM_REASON_REQUIRED', 'source_id': sid, 'detail': f'{upstream - len(records)} upstream rows are not in the capture; state why'})
    return errors

def field_coverage_errors(source_map, rows, base, check_files):
    """Field-level accounting inside every referenced record.

    A populated field of a referenced capture record must be referenced by the
    evidence (columns/fields_used) or carry an explicit exclusion reason; the
    factual correctness of that reason is a human review item, never a PASS.
    Sources whose dimension coverage is blocked/unavailable are not required to
    produce captures at all; that state is accounted by the coverage table.
    """
    errors, review = [], []
    for row in rows:
        if row.get('status') not in VERIFIED or row.get('extraction_method') == 'verified_visual': continue
        source = source_map.get(row.get('source_id'))
        if not source or not check_files: continue
        try:
            path = (base / source['path']).resolve()
            if row.get('extraction_method') == 'csv':
                data = list(csv.DictReader(path.read_text(encoding='utf-8-sig').splitlines()))
            else:
                data = json.loads(path.read_text(encoding='utf-8-sig'))
            record = pointer(data, row.get('selector_or_json_path', ''))
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            continue  # already reported as SOURCE_CAPTURE_INVALID
        if not isinstance(record, dict): continue
        columns = row.get('columns', {'model': 'model_name_raw', 'value': 'value_raw'})
        used = {str(columns.get('model')), str(columns.get('value'))} | {str(k) for k in row.get('fields_used', [])}
        excluded = {}
        for entry in list(row.get('field_exclusions', [])) + list(source.get('field_exclusions', [])):
            if not isinstance(entry, dict) or not str(entry.get('field', '')).strip() or not str(entry.get('reason', '')).strip():
                errors.append({'code': 'FIELD_EXCLUSION_INVALID', 'row': row.get('id')}); continue
            excluded[str(entry['field'])] = str(entry['reason'])
            review.append({'kind': 'field_exclusion_reason', 'ref': f"{row.get('id')}:{entry['field']}",
                           'note': 'exclusion reason correctness is not machine-verifiable'})
        for key in record:
            if key in used or key in excluded: continue
            if record[key] in (None, '', [], {}): continue  # empty placeholders carry no fact
            errors.append({'code': 'FIELD_UNACCOUNTED', 'row': row.get('id'),
                           'detail': f'{key!r} is populated in the captured record but neither referenced nor explicitly excluded'})
    return errors, review

def derived_errors(data, values):
    """Declared arithmetic must recompute from verified rows within one metric and unit."""
    errors = []
    def stated_number(claim):
        try: return number(claim.get('stated'))
        except (ValueError, InvalidOperation, TypeError):
            errors.append({'code': 'DERIVED_STATED_INVALID', 'claim': claim.get('id')}); return None
    for claim in data.get('derived', []):
        cid = claim.get('id'); kind = claim.get('kind')
        resolved, row_ids, metrics = [], [], set()
        for op in claim.get('operands', []):
            if isinstance(op, dict) and isinstance(op.get('row'), str):
                row = values.get(op['row'])
                if row is None: errors.append({'code': 'DERIVED_ROW_UNVERIFIED', 'claim': cid}); resolved = None; break
                resolved.append(Decimal(str(row['value_normalized']))); row_ids.append(op['row'])
                metrics.add((row['metric_name'], row['unit']))
            elif isinstance(op, dict) and 'value' in op and op.get('metric_name') and op.get('unit'):
                try: resolved.append(number(op['value']))
                except ValueError: errors.append({'code': 'DERIVED_OPERAND_INVALID', 'claim': cid}); resolved = None; break
                metrics.add((op['metric_name'], op['unit']))
            else:
                errors.append({'code': 'DERIVED_OPERAND_INVALID', 'claim': cid}); resolved = None; break
        if resolved is None: continue
        if len(metrics) > 1:
            errors.append({'code': 'DERIVED_CROSS_METRIC_REFUSED', 'claim': cid, 'detail': 'operands span multiple metric/unit scopes; raw cross-board spreads are not comparable'}); continue
        approx = bool(claim.get('approx'))
        tolerance = Decimal(str(claim.get('tolerance', 0.02 if approx else 0.001)))
        def mismatch(actual, stated):
            if stated is None: return
            if abs(actual - stated) > tolerance * max(abs(stated), Decimal(1)):
                errors.append({'code': 'DERIVED_VALUE_MISMATCH', 'claim': cid, 'detail': f'computed {actual.normalize():f} vs stated {stated.normalize():f}'})
        if kind == 'ratio' and len(resolved) == 2 and resolved[1] != 0:
            mismatch(resolved[0] / resolved[1], stated_number(claim))
        elif kind == 'sum' and len(resolved) >= 2:
            mismatch(sum(resolved), stated_number(claim))
        elif kind == 'difference' and len(resolved) == 2:
            mismatch(resolved[0] - resolved[1], stated_number(claim))
        elif kind == 'extremum' and len(resolved) >= 2 and claim.get('direction') in ('min', 'max'):
            full = {rid for rid, r in values.items() if (r['metric_name'], r['unit']) in metrics}
            if set(row_ids) != full:
                errors.append({'code': 'EXTREMUM_SET_INCOMPLETE', 'claim': cid, 'detail': f'{len(set(row_ids))} of {len(full)} verified rows in this metric/unit scope; a partial comparison set cannot support a superlative'})
            extreme = (min if claim['direction'] == 'min' else max)(resolved)
            expected = row_ids[resolved.index(extreme)]
            if claim.get('winner') != expected:
                errors.append({'code': 'EXTREMUM_WINNER_MISMATCH', 'claim': cid, 'detail': f"declared winner {claim.get('winner')}, computed {expected}"})
        elif kind == 'rank' and len(resolved) >= 2 and isinstance(claim.get('stated'), int) and claim.get('winner') in row_ids:
            # A prose rank claim must recompute over EVERY verified row in the
            # metric/unit scope; ties share the better ("1224") rank.
            full = {rid for rid, r in values.items() if (r['metric_name'], r['unit']) in metrics}
            if set(row_ids) != full:
                errors.append({'code': 'RANK_SET_INCOMPLETE', 'claim': cid, 'detail': f'{len(set(row_ids))} of {len(full)} verified rows in this metric/unit scope; a partial ranking cannot support a rank claim'})
            winner_value = Decimal(str(values[claim['winner']]['value_normalized']))
            if claim.get('direction') == 'lower_better':
                better = sum(1 for v in resolved if v < winner_value)
            else:
                better = sum(1 for v in resolved if v > winner_value)
            if claim['stated'] != better + 1:
                errors.append({'code': 'RANK_MISMATCH', 'claim': cid, 'detail': f"declared rank {claim['stated']}, computed {better + 1} for {claim.get('winner')}"})
        elif kind == 'comparison' and len(resolved) == 2 and claim.get('direction') in ('gt', 'lt', 'eq'):
            ok = {'gt': resolved[0] > resolved[1], 'lt': resolved[0] < resolved[1], 'eq': resolved[0] == resolved[1]}[claim['direction']]
            if not ok: errors.append({'code': 'DERIVED_COMPARISON_FALSE', 'claim': cid})
        else:
            errors.append({'code': 'DERIVED_KIND_INVALID', 'claim': cid})
    return errors

RATIO_WORDS = re.compile(r'(一半|半价|两倍|双倍|三倍|1/2|\bhalf\b|\btwice\b|\bdouble\b|\btimes\b)')
MULTIPLIER_WORDS = re.compile(r'(\d+(?:\.\d+)?)\s*倍|\b(\d+(?:\.\d+)?)x\b')
SUM_WORDS = re.compile(r'(之和|合计|相加|总和|共达|≈|约等于|等于|\bsum of\b|\badds up to\b|\bsum\s*\()', re.I)
# Only parse literal decimal lists: this is arithmetic checking, never code execution.
SUM_LITERAL = re.compile(r'\bsum\s*\(\s*\[\s*([+-]?\d+(?:\.\d+)?(?:\s*,\s*[+-]?\d+(?:\.\d+)?)*)\s*\]\s*\)\s*`?\s*(?:==|=|等于|equals)\s*`?\s*([+-]?\d+(?:\.\d+)?)', re.I)
SUPERLATIVE_WORDS = re.compile(r'(最低|最高|最大|最小|最强|最弱|最便宜|最贵|榜首|垫底|全场最|全部对象|居首|首位|领跑|lowest|highest|largest|smallest|greatest|cheapest|most expensive)')
RANK_WORDS = re.compile(r'(排名第?\s*\d+|第\s*\d+\s*名|排名\s*第|top\s*\d+|\brank(?:ed|ing)?\s*#?\d+|冠军|亚军|季军|第\s*[一二三四五六七八九十百]+\s*名|排名第?\s*[一二三四五六七八九十百]+|位居第\s*[一二三四五六七八九十百]+)')
COMPARISON_WORDS = re.compile(r'(超过|高于|低于|落后于|领先于|不及|\bmore than\b|\bless than\b|\bhigher than\b|\blower than\b|\bbeats\b|\bbehind\b)')
SPREAD_WORDS = re.compile(r'(波动|跨度|变化幅度|差异最大|variation|spread)')
GLOBAL_SCOPE_WORDS = re.compile(r'(全球市场份额?|global market share|整个市场|全网份额)')
# An exhaustive claim about numbers in an original text cannot be established
# merely by accounting for every row in a model-authored transcription. Refuse
# this specific claim class for independent source review; do not infer that a
# partial enumeration or an exclusion reason exhausts the original document.
SOURCE_NUMERIC_COMPLETENESS = re.compile(
    r'(?:全部|所有|all)\s*(?:可机读|可机器读取|machine[- ]readable)?\s*'
    r'(?:的\s*)?(?:数值论断|数值|数字论断|numeric\s+(?:claims|values))'
    r'.{0,45}?(?:逐条转写|全部转写|已覆盖|均已覆盖|全覆盖|transcribed|covered)', re.I)
SOURCE_COMPLETENESS_REVERSED = re.compile(
    r'(?:来源|原文|source).{0,30}?(?:所有|全部|all).{0,16}?(?:数值|数字|numeric).{0,40}?(?:没有任何遗漏|无遗漏|全部罗列|no omissions)', re.I)
GLOBAL_USERNS_DISABLE = re.compile(
    r'(?:宿主|系统|全局|host|system|globally).{0,18}?'
    r'(?:禁用|关闭|disabled).{0,12}?(?:非特权|unprivileged)?\s*'
    r'(?:用户命名空间|user\s+namespaces?)', re.I)

def prose_numbers(line):
    return {m for m in re.findall(r'\d+(?:\.\d+)?', re.sub(r'[$¥￥,%]', ' ', line))}

def check_prose(report, data):
    """Deterministic scan of final-report prose: declared arithmetic classes must be covered by validated derived claims."""
    findings = []
    rows = data.get('rows', [])
    rows_by_id = {r.get('id'): r for r in rows}
    def canon(value):
        s = str(value).replace(',', '').replace('$', '').replace('%', '').strip()
        if '.' in s: s = s.rstrip('0').rstrip('.')
        return s.lstrip('0') or '0'
    def claim_values(claim):
        vals = []
        for op in claim.get('operands', []):
            if isinstance(op, dict) and isinstance(op.get('row'), str):
                row = rows_by_id.get(op['row'])
                if row is None: return None
                vals.append(canon(row.get('value_normalized')))
            elif isinstance(op, dict) and 'value' in op:
                vals.append(canon(op['value']))
            else:
                return None
        return vals or None
    derived = data.get('derived', [])
    def covered(kind, line_numbers):
        canon_line = {canon(n) for n in line_numbers}
        for claim in derived:
            if claim.get('kind') != kind: continue
            if kind in ('extremum', 'rank'):
                row = rows_by_id.get(claim.get('winner'))
                if row and canon(row.get('value_normalized')) in canon_line: return claim
                continue
            vals = claim_values(claim)
            if kind == 'sum':
                try: stated = canon(number(claim.get('stated')))
                except (ValueError, InvalidOperation, TypeError): continue
                if stated not in canon_line: continue
            if vals and all(v in canon_line for v in vals): return claim
        return None
    def multiplier_covered(line_numbers):
        """A bare multiplier (3倍/3x) is covered when a validated ratio claim states it and one operand is on the line."""
        canon_line = {canon(n) for n in line_numbers}
        for claim in derived:
            if claim.get('kind') != 'ratio': continue
            try: stated = canon(number(claim.get('stated')))
            except (ValueError, InvalidOperation, TypeError): continue
            vals = claim_values(claim)
            if stated in canon_line and vals and any(v in canon_line for v in vals): return claim
        return None
    def semantic_binding(kind, line, claim):
        # This is deliberately a narrow, reviewable check, not a general NLP
        # parser. Ambiguous directions or identities require manual review.
        if not claim: return False
        if re.search(r'不|未|非|没有|并非|不是|假|错误|not\b|never\b|false\b|incorrect\b', line, re.I): return False
        def identity(row, segment):
            name = str(row.get('model_name_raw', '')).strip()
            if not name: return False
            def occurs(value):
                return bool(re.search(r'(?<![\w.-])'+re.escape(value)+r'(?![\w.-])', segment, re.I))
            if occurs(name): return True
            label = name.split(' ')[0]
            identities = {str(r.get('model_name_raw', '')).lower() for r in rows
                          if str(r.get('model_name_raw', '')).split(' ')[0].lower() == label.lower()}
            return len(identities) == 1 and occurs(label)
        def one_value(row, segment):
            name = str(row.get('model_name_raw', '')).strip()
            segment = re.sub(re.escape(name), ' ', segment, flags=re.I) if name else segment
            label = name.split(' ')[0] if name else ''
            segment = re.sub(re.escape(label), ' ', segment, flags=re.I) if label else segment
            nums = re.findall(r'(?<![\w.])\d+(?:\.\d+)?(?![\w.])', segment.replace(',', ''))
            raw = str(row.get('value_raw', '')).replace('$', '').replace(',', '')
            return len(nums) == 1 and bool(raw) and canon(nums[0]) == canon(raw)
        if kind == 'extremum':
            maximum = re.search(r'最高|最大|最强|最贵|榜首|居首|首位|领跑|highest|largest|greatest|most expensive', line, re.I)
            minimum = re.search(r'最低|最小|最弱|最便宜|垫底|lowest|smallest|cheapest', line, re.I)
            if maximum and minimum: return False
            if not maximum and not minimum: return False
            if maximum and claim.get('direction') != 'max': return False
            if minimum and claim.get('direction') != 'min': return False
            winner = rows_by_id.get(claim.get('winner'), {})
            if any(r.get('id') != winner.get('id') and identity(r, line) for r in rows): return False
            return identity(winner, line) and one_value(winner, line)
        if len(list(COMPARISON_WORDS.finditer(line))) != 1: return False
        op = re.search(r'高于|超过|低于|不及|higher than|more than|lower than|less than', line, re.I)
        operands = claim.get('operands', [])
        if not op or len(operands) != 2: return False
        left = rows_by_id.get(operands[0].get('row'), {}) if isinstance(operands[0], dict) else {}
        right = rows_by_id.get(operands[1].get('row'), {}) if isinstance(operands[1], dict) else {}
        if not left or not right: return False
        direction = 'lt' if re.search(r'低于|不及|lower|less', op.group(), re.I) else 'gt'
        if direction != claim.get('direction'): return False
        # Require both subject and value on their respective side of the verb.
        for row, segment in ((left, line[:op.start()]), (right, line[op.end():])):
            if any(r.get('id') != row.get('id') and identity(r, segment) for r in rows): return False
            if not identity(row, segment) or not one_value(row, segment):
                return False
        return True
    value_metrics = {}
    for r in rows:
        for v in (str(r.get('value_normalized', '')), str(r.get('value_raw', ''))):
            value_metrics.setdefault(canon(v), set()).add(r.get('metric_name'))
    value_rows = {}
    for r in rows:
        for v in (str(r.get('value_normalized', '')), str(r.get('value_raw', ''))):
            value_rows.setdefault(canon(v), []).append(r)
    clauses = ((number_line, clause) for number_line, original in enumerate(report.splitlines(), 1)
               for clause in re.split(r'[；;。！？]', original) if clause.strip())
    for number_line, line in clauses:
        if SOURCE_COMPLETENESS_REVERSED.search(line):
            findings.append({'code': 'PROSE_SOURCE_COMPLETENESS_REQUIRES_REVIEW', 'line': number_line, 'text': line.strip()[:200]})
        for claim in SOURCE_NUMERIC_COMPLETENESS.finditer(line):
            prefix = line[max(0, claim.start()-8):claim.start()]
            if not re.search(r'(?:未|无法|不能|并非|not\s+)$', prefix, re.I):
                findings.append({'code': 'PROSE_SOURCE_COMPLETENESS_REQUIRES_REVIEW',
                    'line': number_line, 'text': line.strip()[:200],
                    'detail': 'Source-wide numeric completeness requires independent original-text enumeration; transcription population is insufficient.'})
        for claim in GLOBAL_USERNS_DISABLE.finditer(line):
            if not re.search(r'(?:并未|没有|未|not\s+)(?:禁用|关闭|disabled)', claim.group(), re.I):
                findings.append({'code': 'PROSE_GLOBAL_USERNS_CAUSE_REQUIRES_REVIEW',
                    'line': number_line, 'text': line.strip()[:200],
                    'detail': 'Browser startup failure alone does not prove global user namespace disable; independently verify host and binary-specific policy.'})
        line_numbers = prose_numbers(line)
        for expression in SUM_LITERAL.finditer(line):
            raw_operands = [value.strip() for value in expression.group(1).split(',')]
            raw_values = raw_operands + [expression.group(2)]
            if len(raw_operands) > 1024 or any(len(value) > 256 for value in raw_values):
                findings.append({'code': 'PROSE_SUM_EXPRESSION_REQUIRES_REVIEW', 'line': number_line,
                                 'text': line.strip()[:200], 'detail': 'Literal sum exceeds the bounded checker.'})
                continue
            integer_digits = max(len(value.lstrip('+-').partition('.')[0]) for value in raw_values)
            fraction_digits = max(len(value.partition('.')[2]) for value in raw_values)
            with localcontext() as context:
                context.prec = integer_digits + fraction_digits + len(str(len(raw_operands))) + 2
                matches = sum((Decimal(value) for value in raw_operands), Decimal(0)) == Decimal(expression.group(2))
            if not matches:
                findings.append({'code': 'PROSE_SUM_EXPRESSION_MISMATCH', 'line': number_line,
                                 'text': line.strip()[:200], 'detail': 'Literal sum does not equal the stated value.'})
        matched_rows = [r for n in line_numbers for r in value_rows.get(canon(n), ())]
        if RATIO_WORDS.search(line) and len(line_numbers) >= 2 and not covered('ratio', line_numbers):
            findings.append({'code': 'PROSE_RATIO_UNDECLARED', 'line': number_line, 'text': line.strip()[:200]})
        m = MULTIPLIER_WORDS.search(line)
        if m and not multiplier_covered(line_numbers):
            findings.append({'code': 'PROSE_MULTIPLIER_UNDECLARED', 'line': number_line, 'text': line.strip()[:200]})
        if SUM_WORDS.search(line) and len(line_numbers) >= 2 and not covered('sum', line_numbers):
            findings.append({'code': 'PROSE_SUM_UNDECLARED', 'line': number_line, 'text': line.strip()[:200]})
        if SUPERLATIVE_WORDS.search(line) and not covered('extremum', line_numbers):
            findings.append({'code': 'PROSE_SUPERLATIVE_UNDECLARED', 'line': number_line, 'text': line.strip()[:200]})
        elif SUPERLATIVE_WORDS.search(line) and not semantic_binding('extremum', line, covered('extremum', line_numbers)):
            findings.append({'code': 'PROSE_SUPERLATIVE_BINDING_REQUIRES_REVIEW', 'line': number_line, 'text': line.strip()[:200]})
        if RANK_WORDS.search(line) and line_numbers and not covered('rank', line_numbers):
            findings.append({'code': 'PROSE_RANK_UNDECLARED', 'line': number_line, 'text': line.strip()[:200]})
        if COMPARISON_WORDS.search(line) and not covered('comparison', line_numbers):
            findings.append({'code': 'PROSE_COMPARISON_UNDECLARED', 'line': number_line, 'text': line.strip()[:200]})
        elif COMPARISON_WORDS.search(line) and not semantic_binding('comparison', line, covered('comparison', line_numbers)):
            findings.append({'code': 'PROSE_COMPARISON_BINDING_REQUIRES_REVIEW', 'line': number_line, 'text': line.strip()[:200]})
        if SPREAD_WORDS.search(line) and len(line_numbers) >= 3:
            metrics = set()
            for n in line_numbers: metrics |= value_metrics.get(canon(n), set())
            if len(metrics) > 1:
                findings.append({'code': 'PROSE_CROSS_METRIC_SPREAD', 'line': number_line, 'text': line.strip()[:200]})
            elif not covered('extremum', line_numbers):
                findings.append({'code': 'PROSE_SPREAD_UNDECLARED', 'line': number_line, 'text': line.strip()[:200]})
        # Unit/scope echo: a percent or currency symbol binds to the number it
        # touches, not to every row value on the line; a validated ratio shown
        # as a percentage is a consistent display, not a unit conflict.
        def ratio_percent(number_text):
            try: target = Decimal(number_text)
            except InvalidOperation: return False
            for claim in derived:
                if claim.get('kind') != 'ratio': continue
                try: stated = number(claim.get('stated'))
                except (ValueError, InvalidOperation, TypeError): continue
                if stated != 0 and abs(stated * 100 - target) <= Decimal('0.005') * max(abs(target), Decimal(1)): return True
            return False
        for m in re.finditer(r'(\d+(?:\.\d+)?)\s*%', line):
            rows_n = value_rows.get(canon(m.group(1)), [])
            if rows_n and all(str(r.get('unit')) != 'percent' for r in rows_n) and not ratio_percent(m.group(1)):
                findings.append({'code': 'PROSE_UNIT_MISMATCH', 'line': number_line, 'text': line.strip()[:200], 'detail': f"{m.group(1)}% but covering rows are not percent"})
        for m in re.finditer(r'[$]\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*美元', line):
            text_number = m.group(1) or m.group(2)
            rows_n = value_rows.get(canon(text_number), [])
            if rows_n and all('usd' not in str(r.get('unit', '')).lower() for r in rows_n):
                findings.append({'code': 'PROSE_UNIT_MISMATCH', 'line': number_line, 'text': line.strip()[:200], 'detail': f"'${text_number}' but covering rows are not USD-denominated"})
        if GLOBAL_SCOPE_WORDS.search(line) and matched_rows:
            share_rows = [r for r in matched_rows if r.get('dimension') == 'usage_share']
            if share_rows and all('global' not in str(r.get('population_scope', '')).lower() for r in share_rows):
                findings.append({'code': 'PROSE_SCOPE_OVERREACH', 'line': number_line, 'text': line.strip()[:200], 'detail': 'platform usage share restated as global market share'})
    return {'status': 'REFUSED' if findings else 'PASS', 'findings': findings, 'lines_scanned': len(report.splitlines())}

LINK_PATTERN = re.compile(r'\[([^\]]*)\]\(([^)\s]+)(?:\s+"[^"]*")?\)')

def fetch_remote(url, timeout=10):
    """One unauthenticated reachability attempt; never retries, never solves challenges."""
    from urllib.request import Request, urlopen
    request = Request(url, headers={'User-Agent': 'opencode-files link check (read-only; no challenge solving)'})
    with urlopen(request, timeout=timeout) as response:
        return response.status

def check_links(report, data, base, perform_remote=True):
    """Three independent acceptance paths: local links, remote links, fact sources."""
    findings, remote_results = [], []
    declared = {s.get('url'): s.get('source_id') for s in data.get('sources', []) if s.get('url')}
    extra = {e.get('url'): e.get('reason') for e in data.get('report_links', {}).get('extra_remote', []) if isinstance(e, dict) and e.get('url')}
    local_checked = remote_checked = fact_source_links = 0
    for match in LINK_PATTERN.finditer(report):
        text, url = match.group(1), match.group(2)
        scheme = urlparse(url).scheme
        if scheme in ('http', 'https'):
            remote_checked += 1
            if url in declared:
                fact_source_links += 1
            elif url in extra:
                pass
            else:
                findings.append({'code': 'LINK_SOURCE_UNDECLARED', 'url': url, 'detail': 'remote link is not a declared evidence source; declare it in sources or report_links.extra_remote with a reason'})
            if perform_remote:
                try:
                    status = fetch_remote(url)
                    remote_results.append({'url': url, 'status': status})
                    if not 200 <= status < 400:
                        findings.append({'code': 'REMOTE_LINK_UNREACHABLE', 'url': url, 'detail': f'HTTP {status}'})
                except Exception as exc:
                    remote_results.append({'url': url, 'error': f'{type(exc).__name__}: {exc}'[:200]})
                    findings.append({'code': 'REMOTE_LINK_UNREACHABLE', 'url': url, 'detail': f'{type(exc).__name__}'})
        elif scheme in ('mailto',):
            continue
        elif url.startswith('#'):
            continue
        else:
            local_checked += 1
            target = Path(url.split('#')[0])
            if not target.is_absolute(): target = base / target
            if not target.is_file():
                findings.append({'code': 'LOCAL_LINK_MISSING', 'url': url})
            else:
                hash_note = re.search(r'sha256:([0-9a-f]{64})', text)
                if hash_note and digest(target) != hash_note.group(1):
                    findings.append({'code': 'LOCAL_LINK_HASH_MISMATCH', 'url': url})
    return {'status': 'REFUSED' if findings else 'PASS', 'findings': findings,
            'local_links_checked': local_checked, 'remote_links_checked': remote_checked,
            'fact_source_links': fact_source_links,
            'remote_checks': 'performed' if perform_remote else 'NOT_PERFORMED (offline mode)',
            'remote_results': remote_results}

def pointer(value, locator):
    if locator == '': return value
    if not isinstance(locator, str) or not locator.startswith('/'): raise ValueError('JSON pointer required')
    for segment in locator[1:].split('/'):
        segment = segment.replace('~1', '/').replace('~0', '~')
        value = value[int(segment)] if isinstance(value, list) else value[segment]
    return value

def number(raw):
    """Only explicit common display suffixes; no cross-metric unit conversions."""
    match = re.fullmatch(r'\s*[$¥￥]?\s*([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*([kKmMbBtT]?)\s*%?\s*', str(raw))
    if not match: raise ValueError('unsupported numeric representation')
    return Decimal(match[1].replace(',', '')) * (Decimal(1000) ** ('kmbt'.find(match[2].lower()) + 1) if match[2] else 1)

def source_record(source, row, base):
    """The pointer selects ONE row object; model/value column names are explicit."""
    path = (base / source['path']).resolve()
    if path.stat().st_size > 16 * 1024 * 1024: raise ValueError('source exceeds 16 MiB validation budget')
    if digest(path) != source['sha256']: raise ValueError('SOURCE_HASH_MISMATCH')
    if row['extraction_method'] == 'csv':
        data = list(csv.DictReader(path.read_text(encoding='utf-8-sig').splitlines()))
    else:
        data = json.loads(path.read_text())
    record = pointer(data, row['selector_or_json_path'])
    if not isinstance(record, dict): raise ValueError('ROW_OBJECT_REQUIRED')
    columns = row.get('columns', {'model': 'model_name_raw', 'value': 'value_raw'})
    return record[columns['model']], record[columns['value']]

def publisher_quote_errors(sources, rows, base, check_files):
    """A transcription cannot serve as its own publisher quotation evidence.

    This checks exact retained text and its hash, not semantic completeness or
    publisher authenticity. Parse each capture once even when many rows use it.
    """
    if not check_files:
        return []
    errors, captures, originals = [], {}, {}
    for row in rows:
        if row.get('status') not in VERIFIED or row.get('extraction_method') == 'verified_visual':
            continue
        source = sources.get(row.get('source_id'), {})
        try:
            path = (base / source['path']).resolve()
            if path not in captures:
                if path.stat().st_size > 16 * 1024 * 1024:
                    raise ValueError('capture exceeds 16 MiB validation budget')
                text = path.read_text(encoding='utf-8-sig')
                captures[path] = (list(csv.DictReader(text.splitlines()))
                                  if row.get('extraction_method') == 'csv' else json.loads(text))
            record = pointer(captures[path], row['selector_or_json_path'])
            quote = record.get('publisher_quote') if isinstance(record, dict) else None
            if quote is None or quote == '':
                continue
            if not isinstance(quote, str):
                raise ValueError('publisher_quote must be text')
            ref = row.get('quote_evidence', {}).get('source_id')
            if not ref:
                errors.append({'code': 'PUBLISHER_QUOTE_EVIDENCE_REQUIRED', 'row': row.get('id')})
                continue
            original = sources.get(ref)
            if not original or not all(original.get(k) for k in ('path', 'sha256', 'artifact_id')):
                raise ValueError('original source path, hash and artifact_id required')
            original_path = (base / original['path']).resolve()
            if ref == row.get('source_id') or original_path == path:
                errors.append({'code': 'PUBLISHER_QUOTE_SELF_REFERENCE', 'row': row.get('id')})
                continue
            key = (original_path, original['sha256'])
            if key not in originals:
                if original_path.stat().st_size > 16 * 1024 * 1024:
                    raise ValueError('original exceeds 16 MiB validation budget')
                if digest(original_path) != original['sha256']:
                    raise ValueError('original SOURCE_HASH_MISMATCH')
                originals[key] = original_path.read_text(encoding='utf-8-sig')
            if quote not in originals[key]:
                errors.append({'code': 'PUBLISHER_QUOTE_NOT_IN_ORIGINAL', 'row': row.get('id')})
        except (OSError, UnicodeError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            errors.append({'code': 'PUBLISHER_QUOTE_SOURCE_INVALID', 'row': row.get('id'), 'detail': str(exc)})
    return errors

def validate(data, base=Path('.'), check_files=True):
    errors, warnings = [], []
    def error(code, row=None, detail=None):
        errors.append({'code': code, **({'row': row} if row else {}), **({'detail': str(detail)} if detail else {})})
    if data.get('schema') != 'research-evidence/v1': error('SCHEMA_REQUIRED')
    sources = data.get('sources', [])
    if not isinstance(sources,list): return {'status':'REFUSED','errors':[{'code':'SOURCES_ARRAY_REQUIRED'}]}
    source_map = {s.get('source_id'): s for s in sources}
    if len(source_map) != len(sources): error('DUPLICATE_SOURCE_ID')
    errors.extend(date_errors(source_map, base, check_files))
    coverage = data.get('coverage', [])
    expected = data.get('dimensions', list(DIMENSIONS))
    if not expected or len(set(expected)) != len(expected): error('DIMENSIONS_REQUIRED')
    if set(c.get('dimension') for c in coverage) != set(expected): error('MISSING_COVERAGE_DIMENSION')
    for c in coverage:
        if c.get('status') not in COVERAGE: error('COVERAGE_STATUS', detail=c)
        if c.get('status') != 'success' and not c.get('reason'): error('COVERAGE_GAP_REASON', detail=c.get('dimension'))
        attempts=c.get('attempts',[])
        failed=set()
        for a in attempts:
            route=a.get('route_id');failure=a.get('last_failure_class')
            if not route or not a.get('result'): error('ATTEMPT_RECEIPT_REQUIRED')
            if route in failed: error('REPEATED_FAILED_ROUTE',detail=route)
            if failure in ('403','429','BLOCKED','NEEDS_USER','CANCELLED','PASSIVE_WAIT_EXHAUSTED','PERMISSION_DENIED'): failed.add(route)
        if c.get('status')=='not_equivalent' and not c.get('original_metric'): error('ALTERNATIVE_EQUIVALENCE_REQUIRED')
    entities = data.get('entities', [])
    exact={};aliases={}
    for entity in entities:
        key=(entity.get('model_id'),entity.get('version'))
        if not all(key) or not entity.get('source_id') in source_map or not entity.get('vendor') or not entity.get('family'):
            error('ENTITY_SOURCE_OR_EXACT_VERSION_REQUIRED');continue
        if key in exact: error('DUPLICATE_ENTITY')
        exact[key]=entity
        for raw in entity.get('raw_names',[]): aliases.setdefault(raw,set()).add(key)
    rows=data.get('rows',[]);ids=set();unique={};values={}
    for row in rows:
        rid=row.get('id')
        if not rid or rid in ids: error('UNIQUE_ROW_ID_REQUIRED',rid)
        ids.add(rid)
        for field in REQUIRED:
            if field not in row or row[field] is None or row[field]=='': error('REQUIRED_FIELD',rid,field)
        if row.get('extraction_method') not in METHODS: error('EXTRACTION_METHOD',rid)
        source=source_map.get(row.get('source_id'))
        if not source: error('SOURCE_NOT_FOUND',rid);continue
        if row.get('source_url') != source.get('url') or urlparse(str(row.get('source_url'))).scheme not in ('http','https'):
            error('SOURCE_URL_MISMATCH',rid)
        if row.get('source_data_date') != source.get('data_date'): error('DATA_DATE_MISMATCH',rid)
        if not re.fullmatch(r'(undated|\d{4}-\d{2}-\d{2}(?:T[^\s]+)?)',str(row.get('source_data_date',''))): error('DATA_DATE_OR_UNDATED_REQUIRED',rid)
        if row.get('publisher') != source.get('publisher') or row.get('page_title') != source.get('page_title'): error('SOURCE_METADATA_MISMATCH',rid)
        if row.get('observed_at') != source.get('observed_at'): error('OBSERVATION_TIME_MISMATCH',rid)
        if row.get('evidence_artifact_id') != source.get('artifact_id'): error('ARTIFACT_ID_MISMATCH',rid)
        if row.get('dimension') not in expected: error('UNKNOWN_DIMENSION',rid)
        if row.get('status') not in VERIFIED:
            warnings.append({'code':'UNVERIFIED_ROW_NOT_PUBLISHED','row':rid});continue
        if row.get('identity_status') != 'exact_version': error('IDENTITY_UNRESOLVED',rid)
        key=(row.get('model_id'),row.get('version'))
        if key not in exact or aliases.get(row.get('model_name_raw')) != {key}: error('MODEL_VERSION_MISMATCH',rid)
        # Exact version tokens must actually occur in the preserved source name;
        # a caller-supplied alias map cannot silently turn K3 into K3.1 or 27B into 72B.
        version = str(row.get('version',''))
        if not re.search(r'(?<![\w.])'+re.escape(version)+r'(?![\w.])',str(row.get('model_name_raw','')),re.I): error('VERSION_NOT_IN_RAW_NAME',rid)
        raw_tokens=set(re.findall(r'[a-z]*\d+(?:\.\d+)*(?:[a-z]+)?|\b(?:pro|preview|thinking|flash|max|mini|lite|instruct)\b',str(row.get('model_name_raw','')).lower()))
        version_tokens=set(re.findall(r'[a-z]*\d+(?:\.\d+)*(?:[a-z]+)?|\b(?:pro|preview|thinking|flash|max|mini|lite|instruct)\b',version.lower()))
        if not raw_tokens.issubset(version_tokens): error('VERSION_QUALIFIER_LOSS',rid)
        if row.get('extraction_method') == 'visual_unverified': error('PIXEL_GUESS_NOT_VERIFIED',rid)
        if row.get('status') == 'verified_visual' and row.get('extraction_method') != 'verified_visual': error('VISUAL_METHOD_MISMATCH',rid)
        if row.get('extraction_method') == 'verified_visual':
            if check_files:
                try:
                    if digest(base/source['path']) != source['sha256']: error('SOURCE_HASH_MISMATCH',rid)
                except (KeyError,OSError) as exc: error('SOURCE_CAPTURE_INVALID',rid,exc)
            review=row.get('visual_review',{})
            if row.get('status')!='verified_visual' or not all(review.get(k) for k in ('label','axis','unit','independent_evidence_id')):
                error('INDEPENDENT_VISUAL_CHECK_REQUIRED',rid)
        elif check_files:
            try:
                raw_model, raw_value=source_record(source,row,base)
                if str(raw_model) != row['model_name_raw']: error('RAW_MODEL_MISMATCH',rid)
                if str(raw_value) != str(row['value_raw']): error('RAW_VALUE_MISMATCH',rid)
            except (OSError,ValueError,KeyError,IndexError,TypeError) as exc: error('SOURCE_CAPTURE_INVALID',rid,exc)
        try:
            if number(row['value_raw']) != Decimal(str(row['value_normalized'])): error('NORMALIZATION_MISMATCH',rid)
        except (ValueError,KeyError,InvalidOperation): error('NORMALIZATION_UNSUPPORTED',rid)
        if '%' in str(row.get('value_raw')) and row.get('unit')!='percent': error('PERCENT_UNIT_MISMATCH',rid)
        if row.get('dimension')=='usage_share' and not row.get('population_scope'): error('POPULATION_SCOPE_REQUIRED',rid)
        if row.get('dimension')=='cost_per_task' and not all(row.get(k) for k in ('task_definition','currency','price_date')): error('TASK_COST_DEFINITION_REQUIRED',rid)
        u=(row.get('model_id'),row.get('version'),row.get('source_data_date'),row.get('metric_name'),row.get('metric_definition'),row.get('unit'),row.get('population_scope'))
        value=str(row.get('value_normalized'))
        if u in unique and unique[u]!=value: error('CONFLICT_REQUIRES_SOURCE_REVIEW',rid)
        unique[u]=value;values[rid]=row
    for c in coverage:
        if c.get('status')=='success' and not any(r.get('dimension')==c.get('dimension') and r.get('status') in VERIFIED for r in rows): error('SUCCESS_WITHOUT_EVIDENCE',detail=c.get('dimension'))
    for claim in data.get('claims',[]):
        r=values.get(claim.get('evidence_id'))
        if r is None: error('UNVERIFIED_CLAIM',detail=claim.get('evidence_id'));continue
        for k in ('model_id','version','source_data_date','metric_name','value_normalized','unit'):
            if str(claim.get(k)) != str(r.get(k)): error('CROSS_SECTION_CONFLICT',detail=k)
    errors.extend(publisher_quote_errors(source_map, rows, base, check_files))
    errors.extend(capture_population_errors(source_map, rows, base, check_files))
    field_errors, needs_review = field_coverage_errors(source_map, rows, base, check_files)
    errors.extend(field_errors)
    # Semantic statements the gate cannot auto-adjudicate stay NEEDS_REVIEW;
    # absence from this list is the only machine-issued PASS.
    for source in sources:
        population = source.get('population')
        entries = [population] if isinstance(population, dict) and not isinstance(population.get('segments'), dict) else (list(population.get('segments', {}).values()) if isinstance(population, dict) else [])
        for entry in entries:
            if not isinstance(entry, dict): continue
            for ex in entry.get('excluded', []):
                needs_review.append({'kind': 'population_exclusion_reason', 'ref': source.get('source_id'),
                                     'note': f"excluded {ex.get('count')} records: {str(ex.get('reason', ''))[:120]}"})
            if entry.get('upstream_reason'):
                needs_review.append({'kind': 'upstream_capture_reason', 'ref': source.get('source_id'),
                                     'note': str(entry['upstream_reason'])[:120]})
    for c in coverage:
        if c.get('status') != 'success':
            needs_review.append({'kind': 'coverage_gap', 'ref': c.get('dimension'),
                                 'note': f"{c.get('status')}: {str(c.get('reason', ''))[:120]}"})
    errors.extend(derived_errors(data, values))
    return {'status':'REFUSED' if errors else 'PASS_WITH_GAPS' if warnings or needs_review or any(c.get('status')!='success' for c in coverage) else 'PASS',
            'errors':errors,'warnings':warnings,'needs_review':needs_review,'rows_checked':len(rows),'verified_rows':0 if errors else len(values),
            'candidate_rows':len(values),'coverage':coverage,
            'limits':['Source capture consistency is checked; this does not prove the upstream publisher is correct or that all source rows were captured.', 'Local path/hash validation is not final-client image accessibility.', 'NEEDS_REVIEW items (exclusion reasons, gap reasons, upstream capture reasons) are not machine-proven and must not be reported as PASS.']}

def render(data, base):
    result=validate(data,base)
    if result['errors']: raise ValueError(json.dumps(result,ensure_ascii=False))
    esc=lambda s:str(s).replace('|','\\|').replace('\n',' ')
    lines=['# '+esc(data.get('title','Research evidence report')), '', 'Validation: '+result['status'], '', '## Source coverage', '', '| Dimension | Status | Gap / scope |','|---|---|---|']
    for c in data['coverage']:lines.append('| '+ ' | '.join(esc(c.get(k,'')) for k in ['dimension','status','reason'])+' |')
    lines += ['', '## Verified observations', '', '| Model raw / exact version | Metric / scope | Raw value | Normalized / unit | Source / data date |','|---|---|---|---|---|']
    for r in data['rows']:
        if r.get('status') not in VERIFIED:continue
        source=next(s for s in data['sources'] if s['source_id']==r['source_id'])
        date_kind=source.get('date_evidence',{}).get('kind','undated')
        lines.append('| '+ ' | '.join([esc(r['model_name_raw']+' / '+r['version']),esc(r['metric_name']+' — '+r['metric_definition']+' '+r.get('population_scope','')),esc(r['value_raw']),esc(str(r['value_normalized'])+' '+r['unit']),f"[{esc(r['source_id'])}]({r['source_url']}) / {r['source_data_date']} [{esc(date_kind)}] ({esc(r['extraction_method'])}, {esc(r['id'])})"])+' |')
    lines += ['','## Unverified / gaps', '']
    for r in data['rows']:
        if r.get('status') not in VERIFIED:lines.append('- '+esc(r.get('model_name_raw','unknown'))+': '+esc(r.get('status','unresolved'))+'; exact numerical claim withheld.')
    if result.get('needs_review'):
        lines += ['','## NEEDS_REVIEW (not machine-proven; never report these as PASS)', '']
        for item in result['needs_review']:
            lines.append('- '+esc(item.get('kind','?'))+' @ '+esc(item.get('ref','?'))+': '+esc(item.get('note','')))
    if data.get('derived'):
        rows_by_id={r.get('id'):r for r in data['rows']}
        lines += ['','## Verified derived statements (recomputed by the gate)', '', '| Claim | Kind | Operands | Stated |','|---|---|---|---|']
        for claim in data.get('derived',[]):
            parts=[]
            for op in claim.get('operands',[]):
                if isinstance(op,dict) and 'row' in op:
                    row=rows_by_id.get(op['row']); parts.append(f"{op['row']} ({row.get('value_normalized') if row else '?'})")
                elif isinstance(op,dict): parts.append(str(op.get('value')))
            lines.append('| '+esc(str(claim.get('statement') or claim.get('id')))+' | '+esc(str(claim.get('kind')))+' | '+esc(', '.join(parts))+' | '+esc(str(claim.get('stated','')))+' |')
    lines += ['','Scores with different definitions/units are not combined. Platform share is not global market share. Different dated exact versions remain separate. Capture coverage does not prove model review or final-client delivery. Narrative arithmetic outside the derived-claims table was not checked by this render; run check-prose on the final report before publication.','']
    return '\n'.join(lines)

def ledger_check(data, base):
    errors=[]
    for source in data.get('sources',[]):
        command=[sys.executable,'-B',str(Path(__file__).with_name('files.py')),'inspect',source.get('artifact_id','')]
        result=subprocess.run(command,capture_output=True,text=True,timeout=15)
        try: receipt=json.loads(result.stdout)
        except ValueError: receipt={}
        artifact=receipt.get('artifact',{})
        target=(base/source.get('path','')).resolve()
        if result.returncode or receipt.get('status')!='FOUND' or artifact.get('canonical_path')!=str(target) or artifact.get('content_hash')!=source.get('sha256') or artifact.get('state')!='managed':
            errors.append({'code':'LEDGER_ARTIFACT_MISMATCH','source_id':source.get('source_id')})
    return errors

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('command',choices=['validate','render','check-prose','check-links']);p.add_argument('input',type=Path);p.add_argument('report',type=Path,nargs='?')
    p.add_argument('--ledger',action='store_true',help='Verify registered source identities using the existing read-only controller inspect entrypoint (required before publication).')
    p.add_argument('--offline',action='store_true',help='check-links: skip live remote reachability (remote path then stays NOT_PERFORMED)')
    args=p.parse_args();data=json.loads(args.input.read_text());base=args.input.resolve().parent
    result=validate(data,base)
    if args.ledger:
        result['errors']+=ledger_check(data,base)
        if result['errors']:result.update(status='REFUSED',verified_rows=0)
    if args.command=='render':
        if not args.ledger: raise ValueError('PUBLICATION_REQUIRES_LEDGER_CHECK: use --ledger')
        if result['errors']: raise ValueError(json.dumps(result,ensure_ascii=False))
        print(render(data,base));return
    if args.command=='check-prose':
        if not args.report: p.error('check-prose requires the final report markdown path')
        if result['errors']:
            print(json.dumps({'status':'REFUSED','stage':'validate','errors':result['errors']},ensure_ascii=False,indent=2));sys.exit(1)
        prose=check_prose(args.report.read_text(encoding='utf-8'),data)
        prose['validate_status']=result['status'];prose['needs_review_count']=len(result.get('needs_review',[]));print(json.dumps(prose,ensure_ascii=False,indent=2));sys.exit(1 if prose['status']=='REFUSED' else 0)
    if args.command=='check-links':
        if not args.report: p.error('check-links requires the final report markdown path')
        if result['errors']:
            print(json.dumps({'status':'REFUSED','stage':'validate','errors':result['errors']},ensure_ascii=False,indent=2));sys.exit(1)
        links=check_links(args.report.read_text(encoding='utf-8'),data,base,perform_remote=not args.offline)
        links['validate_status']=result['status'];print(json.dumps(links,ensure_ascii=False,indent=2));sys.exit(1 if links['status']=='REFUSED' else 0)
    print(json.dumps(result,ensure_ascii=False,indent=2));sys.exit(1 if result['errors'] else 0)
if __name__=='__main__': main()
