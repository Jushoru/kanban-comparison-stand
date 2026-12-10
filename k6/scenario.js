// Сценарий нагрузки для стенда "устойчивость бэкенда под конкурентной
// нагрузкой" (ПР3/ПР4). Каждый VU в цикле создаёт карточку в своём списке
// (POST /api/cards — тот самый путь, где сервис берёт FOR UPDATE на строку
// доски) и сразу удаляет её (DELETE /api/cards/:id), чтобы доска не росла
// между повторениями. LIST_IDS и CONCURRENCY приходят из раннера.
import http from 'k6/http';
import { check } from 'k6';
import { Counter } from 'k6/metrics';

const BASE_URL = __ENV.BASE_URL || 'http://localhost:3000/api';
const LIST_IDS = JSON.parse(__ENV.LIST_IDS || '[]');
const CONCURRENCY = Number(__ENV.CONCURRENCY || 1);
const DURATION = __ENV.DURATION || '30s';
const REQUEST_TIMEOUT = __ENV.REQUEST_TIMEOUT || '10s';

if (LIST_IDS.length === 0) {
  throw new Error('LIST_IDS env var is empty — runner must pre-create boards/lists first');
}

const status2xx = new Counter('status_2xx');
const status4xx = new Counter('status_4xx');
const status5xx = new Counter('status_5xx');
const statusOther = new Counter('status_other');
const createFailed = new Counter('create_failed');
const deleteFailed = new Counter('delete_failed');

export const options = {
  scenarios: {
    load: {
      executor: 'constant-vus',
      vus: CONCURRENCY,
      duration: DURATION,
    },
  },
  thresholds: {
    // Пустые пороги: прогон не должен "фейлиться" сам по себе — частота
    // ошибок здесь измеряемая величина, а не критерий провала k6.
    http_req_duration: ['max>=0'],
  },
};

function classify(status) {
  if (status >= 200 && status < 300) status2xx.add(1);
  else if (status >= 400 && status < 500) status4xx.add(1);
  else if (status >= 500) status5xx.add(1);
  else statusOther.add(1);
}

export default function () {
  // Для target=same_board все LIST_IDS одинаковы (длина 1, см. раннер);
  // для target=different_boards у каждого VU — свой список/доска.
  const listId = LIST_IDS[(__VU - 1) % LIST_IDS.length];

  const createRes = http.post(
    `${BASE_URL}/cards`,
    JSON.stringify({ listId, title: `load-vu${__VU}-iter${__ITER}` }),
    { headers: { 'Content-Type': 'application/json' }, timeout: REQUEST_TIMEOUT, tags: { op: 'create' } },
  );
  classify(createRes.status);
  const created = check(createRes, { 'card created (201)': (r) => r.status === 201 });
  if (!created) {
    createFailed.add(1);
    return;
  }

  const id = JSON.parse(createRes.body).id;
  const delRes = http.del(`${BASE_URL}/cards/${id}`, null, {
    timeout: REQUEST_TIMEOUT,
    tags: { op: 'delete' },
  });
  classify(delRes.status);
  if (!check(delRes, { 'card deleted (204)': (r) => r.status === 204 })) {
    deleteFailed.add(1);
  }
}
