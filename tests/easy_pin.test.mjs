// 휴대폰 잠금 PIN이 쉽게 맞힐 수 있는 값인지 (web/field.js easyPin). 화면 흐름은 tests/test_first_use_paper.py.
// 실행: node tests/easy_pin.test.mjs
import * as F from '../web/field.js';

let passed = 0;
const ok = (cond, msg) => {
  if (!cond) { console.error('  ✗', msg); process.exit(1); }
  passed++; console.log('  ✓', msg);
};

ok(typeof F.easyPin === 'function', 'field.js 에 순수 함수 easyPin 이 있음');
for (const pin of ['000000', '1111111', '123456', '234567', '567890', '1234567890', '654321', '987654', '121212', '123123', '12341234'])
  ok(F.easyPin(pin), `쉬운 PIN으로 알림: ${pin}`);
for (const pin of ['246810', '246813', '135790', '908172', '112358', '123457', '1212123'])
  ok(!F.easyPin(pin), `알리지 않음: ${pin}`);
console.log(`쉬운 PIN 시험 ${passed}개 통과`);
