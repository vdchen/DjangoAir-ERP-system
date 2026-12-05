import http from "k6/http";
import { check, sleep } from "k6";

export const options = {
  scenarios: {
    read_search_and_health: {
      executor: "constant-vus",
      vus: 15,
      duration: "30s",
      exec: "readWorkload",
    },
    write_seat_holds: {
      executor: "constant-vus",
      vus: 4,
      duration: "30s",
      exec: "seatHoldWorkload",
    },
  },
  thresholds: {
    http_req_failed: ["rate<0.02"],
    "http_req_duration{endpoint:health}": ["p(95)<150"],
    "http_req_duration{endpoint:search}": ["p(95)<350"],
    "http_req_duration{endpoint:seat_map}": ["p(95)<400"],
  },
};

const BASE_URL = __ENV.BASE_URL || "http://localhost:8080";

export function readWorkload() {
  const tomorrow = new Date(Date.now() + 86400000).toISOString().slice(0, 10);

  const health = http.get(`${BASE_URL}/api/v1/health/ready/`, { tags: { endpoint: "health" } });
  check(health, { "health ready 200": (r) => r.status === 200 });

  const search = http.get(
    `${BASE_URL}/api/v1/flights/search/?destination=LHR&date=${tomorrow}&passengers=1`,
    { tags: { endpoint: "search" } }
  );
  check(search, {
    "flight search 200": (r) => r.status === 200,
    "has request id": (r) => Boolean(r.headers["X-Request-Id"]),
  });

  sleep(0.2);
}

export function seatHoldWorkload() {
  const tomorrow = new Date(Date.now() + 86400000).toISOString().slice(0, 10);
  const search = http.get(
    `${BASE_URL}/api/v1/flights/search/?destination=LHR&date=${tomorrow}&passengers=1`,
    { tags: { endpoint: "search" } }
  );
  if (search.status === 200) {
    const flights = search.json();
    if (Array.isArray(flights) && flights.length > 0) {
      const flightId = flights[0].id;
      const seatMap = http.get(`${BASE_URL}/api/v1/flights/${flightId}/seat-map/`, {
        tags: { endpoint: "seat_map" },
      });
      check(seatMap, { "seat map 200": (r) => r.status === 200 });
    }
  }
  sleep(0.5);
}
