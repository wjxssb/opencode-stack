import test from "node:test";
import assert from "node:assert/strict";
import { parseVerdict } from "../src/decision.js";

test("A1: exact JSON passes cleanly", () => {
  const input = '{"verdict":"pass","reason":"all requirements satisfied"}';
  const res = parseVerdict(input);
  assert.equal(res.ok, true);
  assert.equal(res.verdict, "pass");
  assert.equal(res.reason, "all requirements satisfied");
});

test("A2: fenced JSON passes cleanly", () => {
  const input = '```json\n{"verdict":"pass","reason":"code conforms to specifications"}\n```';
  const res = parseVerdict(input);
  assert.equal(res.ok, true);
  assert.equal(res.verdict, "pass");
  assert.equal(res.reason, "code conforms to specifications");
});

test("A3: leading Chinese prose passes cleanly", () => {
  const input = '审查结论：\n{"verdict":"pass","reason":"经全面审查，未见安全漏洞"}';
  const res = parseVerdict(input);
  assert.equal(res.ok, true);
  assert.equal(res.verdict, "pass");
  assert.equal(res.reason, "经全面审查，未见安全漏洞");
});

test("A4: trailing Chinese prose passes cleanly", () => {
  const input = '{"verdict":"pass","reason":"功能完整"}\n后续中文说明：无需二次修改，可直接合并。';
  const res = parseVerdict(input);
  assert.equal(res.ok, true);
  assert.equal(res.verdict, "pass");
  assert.equal(res.reason, "功能完整");
});

test("A5: multiline JSON passes cleanly", () => {
  const input = `
{
  "verdict": "pass",
  "reason": "multiline formatted JSON is correctly parsed",
  "feedback": "keep up the good work"
}
`;
  const res = parseVerdict(input);
  assert.equal(res.ok, true);
  assert.equal(res.verdict, "pass");
  assert.equal(res.reason, "multiline formatted JSON is correctly parsed");
  assert.equal(res.feedback, "keep up the good work");
});

test("A6: string containing braces does not confuse extractor", () => {
  const input = '{"verdict":"pass","reason":"handled edge case where input contains { and } braces inside string"}';
  const res = parseVerdict(input);
  assert.equal(res.ok, true);
  assert.equal(res.verdict, "pass");
  assert.equal(res.reason, "handled edge case where input contains { and } braces inside string");
});

test("A7: escaped quotes in string are preserved and parsed cleanly", () => {
  const input = '{"verdict":"pass","reason":"user said \\"approve\\" without issues"}';
  const res = parseVerdict(input);
  assert.equal(res.ok, true);
  assert.equal(res.verdict, "pass");
  assert.equal(res.reason, 'user said "approve" without issues');
});

test("A8: malformed JSON strictly fails", () => {
  const badInputs = [
    "{verdict:pass}",
    '{"verdict": "pass", reason: unquoted}',
    "{not even close to json}",
  ];
  for (const input of badInputs) {
    const res = parseVerdict(input);
    assert.equal(res.ok, false, `Expected failure for: ${input}`);
  }
});

test("A9: missing verdict or required fields strictly fails", () => {
  const missingVerdict = '{"reason":"ok but no verdict"}';
  const missingReason = '{"verdict":"pass"}';
  const emptyReason = '{"verdict":"pass","reason":"   "}';

  assert.equal(parseVerdict(missingVerdict).ok, false);
  assert.equal(parseVerdict(missingReason).ok, false);
  assert.equal(parseVerdict(emptyReason).ok, false);
});

test("A10: two conflicting verdict objects fail closed", () => {
  const conflicting = `
{"verdict":"pass","reason":"initial check passed"}
{"verdict":"changes_requested","reason":"critical regression found"}
`;
  const res = parseVerdict(conflicting);
  assert.equal(res.ok, false);
  assert.match(res.reason, /conflicting/i);
});

test("A11: reasoning / thought block preceding final JSON passes cleanly", () => {
  const input = `
<thought>
The worker implemented the contract fix.
Should I approve?
Let's verify lines 10-20. Everything is clean.
</thought>
最终结果：
{
  "verdict": "pass",
  "reason": "independent reasoning concluded with complete approval"
}
后续说明
`;
  const res = parseVerdict(input);
  assert.equal(res.ok, true);
  assert.equal(res.verdict, "pass");
  assert.equal(res.reason, "independent reasoning concluded with complete approval");
});

test("A12: empty or non-string output fails cleanly", () => {
  assert.equal(parseVerdict("").ok, false);
  assert.equal(parseVerdict("   \n\t  ").ok, false);
  assert.equal(parseVerdict(null).ok, false);
  assert.equal(parseVerdict(undefined).ok, false);
  assert.equal(parseVerdict(12345).ok, false);
});
