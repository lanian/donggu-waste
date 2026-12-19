// 휴대폰 사진 저장 실패 뒤 처리 (web/field.js photoRetryPlan). 화면 쪽 흐름은 tests/test_mobile_photo_retry.py.
// 실행: node tests/photo_retry.test.mjs
import * as F from '../web/field.js';

let passed = 0;
const ok = (cond, msg) => {
  if (!cond) { console.error('  ✗', msg); process.exit(1); }
  passed++; console.log('  ✓', msg);
};
const plan = (converted, fails) => F.photoRetryPlan({ converted, fails });

ok(typeof F.photoRetryPlan === 'function', 'field.js 에 순수 함수 photoRetryPlan 이 있음');

// 저장 실패(JPEG로 바꾼 뒤 암호화 저장 실패): 몇 번을 실패해도 버리지 않고 다시 저장한다
const delays = [1, 2, 3, 4, 5, 50, 5000].map((n) => plan(true, n));
ok(delays.every((p) => p.action === 'retry'), '저장 실패는 몇 번이든 다시 저장(버리기·다시 찍기로 넘기지 않음)');
ok(delays.every((p) => Number.isFinite(p.delayMs) && p.delayMs >= 1000), '다시 저장은 항상 간격을 둠(연달아 시도하지 않음)');
ok(delays.every((p, i) => i === 0 || p.delayMs >= delays[i - 1].delayMs), '실패가 이어질수록 간격이 줄지 않음');
ok(delays.at(-1).delayMs === F.PHOTO_RETRY_MS.at(-1) && delays.at(-1).delayMs <= 60000, '간격은 1분을 넘지 않음(저장소가 돌아오면 곧 저장)');

// 변환 실패(그림 파일을 읽지 못함): 간격을 두고 몇 번만 더 해 보고 다시 찍기 안내
ok(plan(false, 1).action === 'retry' && plan(false, F.PHOTO_CONVERT_TRIES - 1).action === 'retry', '변환 실패도 처음 몇 번은 간격을 두고 다시 시도');
ok(plan(false, 1).delayMs === plan(true, 1).delayMs, '처음 기다리는 시간은 저장 실패와 같음');
ok(plan(false, F.PHOTO_CONVERT_TRIES).action === 'retake' && plan(false, F.PHOTO_CONVERT_TRIES + 5).action === 'retake', '끝내 읽지 못하면 다시 찍기 안내');
ok(F.PHOTO_CONVERT_TRIES >= 2 && F.PHOTO_CONVERT_TRIES <= F.PHOTO_RETRY_MS.length, '변환 재시도 횟수는 간격 표 안에서 정함');

// 이상한 횟수(0·음수·글자)는 첫 실패로 본다: 간격 표 밖을 읽어 undefined 를 돌려주지 않는다
ok([0, -3, NaN, undefined, '둘'].every((n) => plan(true, n).delayMs === F.PHOTO_RETRY_MS[0]), '횟수가 이상해도 첫 간격을 돌려줌');

console.log(`\n통과 ${passed}개`);
