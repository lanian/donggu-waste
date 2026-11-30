import test from 'node:test';
import assert from 'node:assert/strict';
import { validateGuestList } from '../web/guest-list.js';

const list = {schema:'dg.guest-work/3', crew:'가상팀', crew_id:'fixture', work_date:'2026-12-01',
  assign_ver:1, issue_no:1, ticket:'opaque', return_key:'A'.repeat(43),
  stops:[{seq:2,dong:'가상동',address:'가상로 1',items:[]}],
  route:[{kind:'stop',seq:2,point:[35.1,126.9]}, {kind:'mid',label:'중간'}, {kind:'final',label:'최종'},
         {kind:'depot',label:'차고지',point:[35.2,126.8]}]};

test('확정 노선 QR은 주변 거리의 포함 여부와 관계없이 열린다', () => {
  const custom = {...list,route:[...list.route.slice(0,-1), {kind:'end',label:'집결지'}]};
  assert.deepEqual(validateGuestList(custom), custom);
  assert.throws(() => validateGuestList({...custom,route:[...custom.route,list.route.at(-1)]}), /형식/);
  assert.deepEqual(validateGuestList(list), list);
  assert.deepEqual(validateGuestList({...list,nearby:{2:[]}}).nearby, {2:[]});
  assert.deepEqual(validateGuestList({...list,stops:[],route:list.route.slice(-2)}).stops, []);
});
test('노선은 같은 QR 수거지 순서, 유효 좌표, 한 번의 최종 하차·복귀만 허용한다', () => {
  for (const route of [[], [{kind:'stop',seq:1}], [...list.route,list.route[1]], [...list.route,list.route[3]],
    [{...list.route[0],point:[null,126]}], [{...list.route[0],name:'숨김'}], [{...list.route[0],point:[91,126]}],
    [list.route[0],{kind:'mid',label:'중간',phone:'숨김'}], [list.route[0],list.route[0]], [list.route[0],list.route[2],list.route[2]]]) {
    assert.throws(() => validateGuestList({...list,route}), /형식/);
  }
  assert.throws(() => validateGuestList({...list,schema:'dg.guest-work/2'}), /형식/);
});
