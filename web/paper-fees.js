import { BUILTIN_FEES } from './fees-data.js';
import { feeCalculator } from './fee-calculator.js';

const host = document.getElementById('calculator');
function showCalculator() {
  if (location.hash !== '#' + encodeURIComponent(BUILTIN_FEES.version_id)) {
    const message = document.createElement('p');
    message.setAttribute('role', 'alert');
    message.className = 'card callout warn';
    message.textContent = location.hash
      ? '배차표와 휴대폰의 요금표가 다릅니다. 종이에 수량을 적고 PC 담당자에게 적용 단가를 확인하세요.'
      : '배차표의 현장 추가품목 계산기 QR을 읽어 적용 요금표를 확인하세요.';
    host.replaceChildren(message);
    return;
  }
  const instruction = document.createElement('p');
  instruction.textContent = '한 방문에서 추가한 품목과 수량을 담으세요. 감면 전 합계를 배차표에 적고 다음 방문은 품목을 비운 뒤 계산하세요.';
  host.replaceChildren(instruction, feeCalculator({ table: BUILTIN_FEES, source: '배차표 요금표 기준' }));
}

showCalculator();
addEventListener('hashchange', showCalculator);
if ('serviceWorker' in navigator) navigator.serviceWorker.register('./sw.js').catch(() => {});
