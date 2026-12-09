import http from "k6/http";
import { check } from "k6";
import { Counter, Rate, Trend } from "k6/metrics";

// Configurable parameters via environment variables:
//   GATEWAY_URL (default: http://localhost:8000/v1/rpc)
//   API_KEY     (required when gateway auth is enabled)
//   RATE        (target requests/second: 10, 25, 50, 100)
//   DURATION    (test duration, e.g., 30s, 60s)
const GATEWAY_URL = __ENV.GATEWAY_URL || "http://localhost:8000/v1/rpc";
const API_KEY = __ENV.API_KEY || "";
const TARGET_RATE = parseInt(__ENV.RATE || "10", 10);
const DURATION = __ENV.DURATION || "30s";

const rpcLatency = new Trend("kubechain_k6_rpc_latency_ms", true);
const rpcErrorRate = new Rate("kubechain_k6_rpc_error_rate");
const cacheHits = new Counter("kubechain_k6_cache_hits");
const cacheMisses = new Counter("kubechain_k6_cache_misses");

export const options = {
  scenarios: {
    constant_rpc_load: {
      executor: "constant-arrival-rate",
      rate: TARGET_RATE,
      timeUnit: "1s",
      duration: DURATION,
      preAllocatedVUs: Math.max(10, TARGET_RATE),
      maxVUs: Math.max(50, TARGET_RATE * 2),
    },
  },
  thresholds: {
    http_req_failed: ["rate<0.05"],
    http_req_duration: ["p(95)<500"],
  },
};

const PAYLOADS = [
  JSON.stringify({ jsonrpc: "2.0", method: "eth_chainId", params: [], id: 1 }),
  JSON.stringify({ jsonrpc: "2.0", method: "eth_blockNumber", params: [], id: 2 }),
  JSON.stringify({
    jsonrpc: "2.0",
    method: "eth_getBlockByNumber",
    params: ["latest", false],
    id: 3,
  }),
];

export default function () {
  const idx = (__ITER + __VU) % PAYLOADS.length;
  const headers = { "Content-Type": "application/json" };
  if (API_KEY) {
    headers["X-API-Key"] = API_KEY;
  }

  const res = http.post(GATEWAY_URL, PAYLOADS[idx], { headers });

  rpcLatency.add(res.timings.duration);

  const ok = check(res, {
    "status is 200": (r) => r.status === 200,
    "valid jsonrpc": (r) => {
      try {
        const body = r.json();
        return body && body.jsonrpc === "2.0" && body.result !== undefined;
      } catch (_) {
        return false;
      }
    },
  });

  rpcErrorRate.add(!ok);

  const xCache = res.headers["X-Cache"] || res.headers["x-cache"];
  if (xCache === "HIT") {
    cacheHits.add(1);
  } else if (xCache === "MISS") {
    cacheMisses.add(1);
  }
}
