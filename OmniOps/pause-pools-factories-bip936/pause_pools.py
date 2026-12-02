"""
BIP-936 follow-up: send the per-pool calls from the EOA that received the grants.

Reads pools/<chain>/<action>.csv (sorted by TVL, highest first), re-checks each pool's live state,
simulates the call from the EOA, sends it, and confirms the post-state. Pools already handled
are skipped, so re-running resumes where it left off. Sent txs are appended to
pools/<chain>/<action>.sent.csv.

Modes:
  --dry-run   eth_call from the EOA only, nothing is sent (no password needed)
  --fork      run against a local anvil fork with the EOA impersonated (no password needed)
  (default)   live: decrypts the brownie keystore in-process (eth-account, as brownie's accounts.load does)
              and signs locally; the key only lives in memory, nothing secret is written or passed to a subprocess

v2-update-fee-cache is permissionless, so it is batched: each tx is one Multicall3 aggregate3 of
updateProtocolFeePercentageCache() calls with allowFailure, so one bad pool can't sink the rest. Pools are
re-probed and the update simulated live first; only pools the update actually zeroes are sent. Each pool is
confirmed from its own cache-update events in the receipt plus a state read-back.

Examples:
  python3 pause_pools.py v3-enable-recovery-mode --chains avalanche,optimism --limit 3 --dry-run
  python3 pause_pools.py v2-enable-recovery-mode --chains avalanche,optimism --limit 3 --dry-run
  python3 pause_pools.py v2-update-fee-cache --chains avalanche,optimism --limit 3 --dry-run
  python3 pause_pools.py v3-pause --chains arbitrum,base --limit 3 --dry-run
  python3 pause_pools.py v3-pause --chains arbitrum,base --limit 3 --fork
  python3 pause_pools.py v3-pause --chains arbitrum,base --limit 3
  python3 pause_pools.py v3-pause --chains all

Requires foundry (cast, anvil), DRPC_KEY in the environment, and web3 + eth-account for live mode.
Run it with the repo's brownie venv, which has both:
  ../../action-scripts/brownie/.venv/bin/python pause_pools.py ...
"""
import argparse, csv, getpass, json, os, socket, subprocess, sys, time, urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
EOA = "0x4BC8121278056BFCaC2BD14D455659224d6dDf48"
KEYSTORE = os.path.expanduser("~/.brownie/accounts/bal_deployer.json")
V3_VAULT = "0xbA1333333333a1BA1108E8412f11850A5C319bA9"
V2_VAULT = "0xBA12222222228d8Ba445958a75a0704d566BF2C8"
MULTICALL3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
DRPC = {"arbitrum": "arbitrum", "avalanche": "avalanche", "base": "base", "gnosis": "gnosis",
        "hyperevm": "hyperliquid", "monad": "monad", "optimism": "optimism", "plasma": "plasma", "polygon": "polygon",
        "mainnet": "ethereum"}
EXPLICIT_ONLY = {"mainnet"}  # never included in --chains all


def cast(*args, env=None, check=True):
    r = subprocess.run(["cast", *args], capture_output=True, text=True, env=env)
    if check and r.returncode:
        raise RuntimeError(r.stderr.strip()[-500:])
    return r


# --- actions -------------------------------------------------------------------------------------
# Each action: which csv to read, how to tell whether a pool still needs the call, and the call itself.
# v2 actions (v2-pause, v2-enable-recovery-mode, v2-update-fee-cache) go here later.

def v3_paused_state(rpc, pool):
    out = cast("call", V3_VAULT, "getPoolPausedState(address)(bool,uint32,uint32,address)", pool, "--rpc-url", rpc).stdout.split()
    return out[0] == "true", int(out[1])


def v3_pause_needed(rpc, pool):
    paused, window_end = v3_paused_state(rpc, pool)
    if paused:
        return False, "already paused"
    if window_end <= time.time():
        return False, "pause window expired"
    return True, ""


# v2 protocol fee caches come in two interfaces:
#   A  getProtocolFeePercentageCache(feeType) / updateProtocolFeePercentageCache()   (2022-09 onward)
#   B  getCachedProtocolSwapFeePercentage()   / updateCachedProtocolSwapFeePercentage()   (e.g. StablePhantom)
FEE_IFACES = {
    "A": {"reads": ["0x70464016" + "0" * 64, "0x70464016" + "0" * 63 + "2"], "update": "0x0da0669c",
          # ProtocolFeePercentageCacheUpdated(uint256 indexed feeType, uint256 percentage), and ManagedPool's
          # ProtocolFeePercentageCacheUpdated(bytes32 packedCaches) which packs swap/yield/aum into one word
          "events": ["0x6bfb689528fa96ec1ad670ad6d6064be1ae96bfd5d2ee35c837fd0fe0c11959a",
                     "0xc3f0acc358200d8e08ac6ce20bc2f9f27893a344f813bf682b7859b3e521502e"]},
    "B": {"reads": ["0x8d2334e0"], "update": "0xd60575ca",
          "events": ["0x6e4e298b4a98488a054248cfb63661894b93fb9fd398cc9eca58e39215954eb7"]},
}
FEE_EVENTS = {t for iface in FEE_IFACES.values() for t in iface["events"]}
V2_PAUSED_STATE = "0x1c0de051"


def rpc_post(url, payload, timeout=90):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json", "User-Agent": "bip936"})
    return json.load(urllib.request.urlopen(req, timeout=timeout))


def eth_calls(url, items, batch=100):
    """[(to, data)] -> [hex result or None], via JSON-RPC batches"""
    out = []
    for i in range(0, len(items), batch):
        chunk = items[i:i + batch]
        res = rpc_post(url, [{"jsonrpc": "2.0", "id": j, "method": "eth_call", "params": [{"to": to, "data": d}, "latest"]}
                             for j, (to, d) in enumerate(chunk)])
        by_id = {r["id"]: r for r in res}
        for j in range(len(chunk)):
            v = by_id.get(j, {}).get("result")
            out.append(v if v and v != "0x" else None)
    return out


def aggregate3_data(calls, allow_failure=True):
    from eth_abi import encode
    return "0x82ad56cb" + encode(["(address,bool,bytes)[]"], [[(to, allow_failure, bytes.fromhex(d[2:])) for to, d in calls]]).hex()


def aggregate3_gas(url, calls):
    """Gas for an allowFailure batch, estimated on the strict (allowFailure=false) version: with allowFailure the tx never
    reverts, so a plain estimate can settle on a limit where the last sub-calls silently run out of gas."""
    r = rpc_post(url, {"jsonrpc": "2.0", "id": 1, "method": "eth_estimateGas",
                       "params": [{"from": EOA, "to": MULTICALL3, "data": aggregate3_data(calls, allow_failure=False)}]})
    if "error" in r:
        raise RuntimeError(f"strict batch estimate failed: {r['error']}")
    return int(int(r["result"], 16) * 1.3)


def aggregate3_sim(url, calls):
    from eth_abi import decode
    r = rpc_post(url, {"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                       "params": [{"from": EOA, "to": MULTICALL3, "data": aggregate3_data(calls)}, "latest"]}, 120)
    if "error" in r:
        raise RuntimeError(r["error"])
    return [(ok, "0x" + ret.hex()) for ok, ret in decode(["(bool,bytes)[]"], bytes.fromhex(r["result"][2:]))[0]]


def fee_cache_probe(url, pools):
    """live: {pool: (iface, [cache values], paused)} for pools that still hold a non-zero swap/yield cache"""
    items = []
    for p in pools:
        items += [(p, V2_PAUSED_STATE), (p, FEE_IFACES["A"]["reads"][0]), (p, FEE_IFACES["A"]["reads"][1]), (p, FEE_IFACES["B"]["reads"][0])]
    r = eth_calls(url, items)
    out = {}
    for i, p in enumerate(pools):
        ps, a0, a2, b = r[4 * i: 4 * i + 4]
        iface, vals = ("A", [a0, a2]) if a0 else (("B", [b]) if b else (None, []))
        vals = [int(v[2:66], 16) for v in vals if v]
        out[p] = (iface, vals, bool(int(ps[2:66], 16)) if ps else None)
    return out


def fee_cache_zeroed(url, pools):
    probe = fee_cache_probe(url, pools)
    return {p: probe[p][0] is not None and not any(probe[p][1]) for p in pools}


def v2_in_recovery(rpc, pool):
    return cast("call", pool, "inRecoveryMode()(bool)", "--rpc-url", rpc).stdout.strip() == "true"


ALLOW_UNCOLLECTABLE = False  # set by --allow-uncollectable-fees
_collector_fee = {}


def v2_collector_swap_fee(rpc):
    """legacy pools without a fee cache read the swap fee live from the ProtocolFeesCollector"""
    if rpc not in _collector_fee:
        collector = cast("call", V2_VAULT, "getProtocolFeesCollector()(address)", "--rpc-url", rpc).stdout.strip()
        _collector_fee[rpc] = int(cast("call", collector, "getSwapFeePercentage()(uint256)", "--rpc-url", rpc).stdout.split()[0])
    return _collector_fee[rpc]


def v2_recovery_needed(rpc, pool):
    if v2_in_recovery(rpc, pool):
        return False, "already in recovery mode"
    # the fee-cache update collects accrued protocol fees; recovery mode forgoes them, so the cache must be 0 first
    iface, vals, _ = fee_cache_probe(rpc, [pool])[pool]
    if iface is None:
        if v2_collector_swap_fee(rpc):
            return False, "no fee cache and the ProtocolFeesCollector swap fee is not 0"
    elif any(vals):
        update_ok = aggregate3_sim(rpc, [(pool, FEE_IFACES[iface]["update"])])[0][0]
        if update_ok:
            return False, "fee cache not 0 yet: run v2-update-fee-cache first"
        if not ALLOW_UNCOLLECTABLE:
            return False, "fee cache not 0 and the update reverts, so fees can't be collected (see --allow-uncollectable-fees)"
    return True, ""


ACTIONS = {
    "v2-enable-recovery-mode": {
        "csv": "v2-enable-recovery-mode.csv",
        # the csv maps every recovery-capable pool; only act where the EOA holds the pool's enableRecoveryMode role
        "row_skip": lambda row: None if row.get("eoa_has_role") == "True" else "EOA has no enableRecoveryMode role for this pool",
        "needed": v2_recovery_needed,
        "call": lambda pool: (pool, "enableRecoveryMode()", []),
        "done": v2_in_recovery,
    },
    "v2-update-fee-cache": {
        "csv": "v2-update-fee-cache.csv",
        "batch": True,
        "plan": lambda rpc, rows: fee_cache_plan(rpc, rows),
        "confirm": lambda rpc, pools, logs: fee_cache_confirm(rpc, pools, logs),
    },
    "v3-enable-recovery-mode": {
        # permissionless while the pool is paused, so batched; reads the v3 pause list (the pools we paused)
        "csv": "v3-pause.csv",
        "batch": True,
        "plan": lambda rpc, rows: v3_recovery_plan(rpc, rows),
        "confirm": lambda rpc, pools, logs: v3_recovery_confirm(rpc, pools, logs),
        "log": "v3-enable-recovery-mode.sent.csv",
    },
    "v3-pause": {
        "csv": "v3-pause.csv",
        "needed": v3_pause_needed,
        "call": lambda pool: (V3_VAULT, "pausePool(address)", [pool]),
        "done": lambda rpc, pool: v3_paused_state(rpc, pool)[0],
    },
    "v3-pause-partners": {
        # December follow-up: the partner pools left out of v3-pause.csv (exhaustive on-chain scan of PoolRegistered)
        "csv": "v3-pause-partners.csv",
        "needed": v3_pause_needed,
        "call": lambda pool: (V3_VAULT, "pausePool(address)", [pool]),
        "done": lambda rpc, pool: v3_paused_state(rpc, pool)[0],
    },
}


# --- signing -------------------------------------------------------------------------------------

def load_signer():
    from eth_account import Account
    with open(KEYSTORE) as fh:
        keystore = json.load(fh)
    key = Account.decrypt(keystore, getpass.getpass(f"keystore password ({os.path.basename(KEYSTORE)}): "))
    return Account.from_key(key)


MIN_TIP_GWEI = 0.0   # set from --min-tip-gwei
MAX_BASE_FEE_GWEI = 0.0  # set from --max-base-fee-gwei (0 = no limit)
BUMP_AFTER = 60      # seconds pending before re-sending the same nonce with higher fees
MAX_BUMPS = 6


def log(msg):
    print(f"    [{datetime.now(timezone.utc).strftime('%H:%M:%S')}] {msg}", flush=True)


def send_signed(account, url, to, sig, call_args, legacy, data=None, gas=None):
    from web3 import Web3
    from web3.exceptions import TransactionNotFound
    w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 60}))
    # POA chains (e.g. Polygon) carry >32 bytes of block extraData, which web3 rejects without this middleware
    try:
        from web3.middleware import geth_poa_middleware as poa  # web3 v6
    except ImportError:
        from web3.middleware import ExtraDataToPOAMiddleware as poa  # web3 v7
    w3.middleware_onion.inject(poa, layer=0)
    if MAX_BASE_FEE_GWEI and not legacy:
        waited = 0
        while (base := w3.eth.get_block("latest")["baseFeePerGas"]) > MAX_BASE_FEE_GWEI * 1e9:
            if waited % 300 == 0:
                log(f"base fee {base / 1e9:.3f} gwei > --max-base-fee-gwei {MAX_BASE_FEE_GWEI}, waiting")
            time.sleep(12)
            waited += 12
    n_latest = w3.eth.get_transaction_count(account.address, "latest")
    n_pending = w3.eth.get_transaction_count(account.address, "pending")
    if n_pending != n_latest:
        log(f"warning: nonce latest {n_latest} != pending {n_pending} (earlier tx still in mempool?)")
    tx = {"from": account.address, "to": Web3.to_checksum_address(to), "value": 0,
          "data": data or cast("calldata", sig, *call_args).stdout.strip(),
          "nonce": n_pending, "chainId": w3.eth.chain_id}
    tx["gas"] = gas or int(w3.eth.estimate_gas(tx) * 1.3)
    min_tip = int(MIN_TIP_GWEI * 1e9)
    if legacy:
        tx["gasPrice"] = max(w3.eth.gas_price, min_tip)
    else:
        # eth_maxPriorityFeePerGas is unreliable behind dRPC's load balancer (0 or a few k wei depending on the node);
        # use the median of the 25th-percentile tip actually paid over the last 10 blocks instead
        hist = w3.eth.fee_history(10, "latest", [25])
        paid = sorted(r[0] for r in hist["reward"])
        tip = max(paid[len(paid) // 2], min_tip)
        base = w3.eth.get_block("latest")["baseFeePerGas"]
        tx["maxPriorityFeePerGas"] = tip
        tx["maxFeePerGas"] = 2 * base + tip
    hashes = []

    def submit():
        signed = account.sign_transaction(tx)
        raw = getattr(signed, "raw_transaction", None) or signed.rawTransaction
        try:
            h = w3.eth.send_raw_transaction(raw).hex()
        except Exception as e:
            msg = str(e)
            if "nonce too low" in msg.lower() or "already known" in msg.lower():
                log(f"submit says '{msg[:80]}' -> an earlier version is in/landed; keep waiting")
                return
            raise
        hashes.append(h)
        fees = (f"gasPrice {tx['gasPrice'] / 1e9:.4f}" if legacy else
                f"tip {tx['maxPriorityFeePerGas'] / 1e9:.4f} maxFee {tx['maxFeePerGas'] / 1e9:.4f}")
        log(f"submitted nonce {tx['nonce']} gas {tx['gas']} {fees} gwei -> {h}")

    submit()
    t0 = last = time.time()
    bumps = 0
    while True:
        for h in reversed(hashes):
            try:
                receipt = w3.eth.get_transaction_receipt(h)
            except TransactionNotFound:
                receipt = None
            if receipt:
                log(f"mined in block {receipt['blockNumber']} after {time.time() - t0:.0f}s status {receipt['status']} {h}")
                break
        else:
            receipt = None
        if receipt:
            break
        if w3.eth.get_transaction_count(account.address, "latest") > tx["nonce"]:
            # mined, but the node serving receipts lags; give it a moment
            log("nonce consumed, waiting for receipt to show up")
            if time.time() - last > 120:
                raise RuntimeError(f"nonce {tx['nonce']} consumed but no receipt for {hashes}; check the explorer")
        elif time.time() - last >= BUMP_AFTER:
            if bumps >= MAX_BUMPS:
                raise RuntimeError(f"nonce {tx['nonce']} still pending after {MAX_BUMPS} fee bumps: {hashes}")
            bumps += 1
            base = w3.eth.get_block("latest")["baseFeePerGas"]
            if legacy:
                tx["gasPrice"] = int(tx["gasPrice"] * 1.5)
            else:
                tx["maxPriorityFeePerGas"] = max(int(tx["maxPriorityFeePerGas"] * 1.5), min_tip, 5 * 10 ** 7)
                tx["maxFeePerGas"] = max(int(tx["maxFeePerGas"] * 1.5), 2 * base + tx["maxPriorityFeePerGas"])
            log(f"still pending after {time.time() - t0:.0f}s (base fee {base / 1e9:.3f} gwei), bump #{bumps}")
            submit()
            last = time.time()
        else:
            log(f"pending {time.time() - t0:.0f}s ...")
        time.sleep(6)
    return {"status": receipt["status"], "transactionHash": receipt["transactionHash"].hex(), "blockNumber": hex(receipt["blockNumber"]),
            "gasUsed": receipt["gasUsed"],
            "logs": [{"address": l["address"], "topics": [t.hex() for t in l["topics"]], "data": l["data"].hex() if hasattr(l["data"], "hex") else l["data"]}
                     for l in receipt["logs"]]}


# --- runner --------------------------------------------------------------------------------------

def free_port():
    s = socket.socket()
    s.bind(("", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_fork(url):
    port = free_port()
    proc = subprocess.Popen(["anvil", "--fork-url", url, "--port", str(port), "--silent", "--auto-impersonate", "--no-rate-limit"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    rpc = f"http://127.0.0.1:{port}"
    for _ in range(180):  # polygon forks can take over a minute to come up
        if cast("block-number", "--rpc-url", rpc, check=False).returncode == 0:
            cast("rpc", "anvil_setBalance", EOA, "0x56BC75E2D63100000", "--rpc-url", rpc)
            return proc, rpc
        time.sleep(1)
    proc.terminate()
    raise RuntimeError("anvil fork did not start")


def read_pools(chain, action):
    path = os.path.join(HERE, "pools", chain, ACTIONS[action]["csv"])
    if not os.path.exists(path):
        return []
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def log_sent(chain, action, row):
    path = os.path.join(HERE, "pools", chain, ACTIONS[action].get("log") or ACTIONS[action]["csv"].replace(".csv", ".sent.csv"))
    new = not os.path.exists(path)
    with open(path, "a", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["time", "pool", "name", "tx", "status", "block", "done_after"])
        if new:
            w.writeheader()
        w.writerow(row)


def fee_cache_plan(rpc, rows):
    """v2-update-fee-cache: live probe + simulated update/read-back; only pools the update actually zeroes are sent."""
    probe = fee_cache_probe(rpc, list(rows))
    todo, skips = [], []
    for p, (iface, vals, paused) in probe.items():
        why = ("no fee cache" if iface is None else "paused (update reverts)" if paused else "cache already 0" if not any(vals) else "")
        if why:
            skips.append((p, why))
        else:
            todo.append((p, iface))
    sim_ok = []
    for i in range(0, len(todo), 40):
        chunk, calls = todo[i:i + 40], []
        for p, iface in chunk:
            calls += [(p, FEE_IFACES[iface]["update"])] + [(p, d) for d in FEE_IFACES[iface]["reads"]]
        res, k = aggregate3_sim(rpc, calls), 0
        for p, iface in chunk:
            n = 1 + len(FEE_IFACES[iface]["reads"])
            (u_ok, u_ret), reads = res[k], res[k + 1: k + n]
            k += n
            if u_ok and all(ok and int(ret[2:66] or "0", 16) == 0 for ok, ret in reads):
                sim_ok.append((p, p, FEE_IFACES[iface]["update"]))
            else:
                skips.append((p, f"simulated update {'reverts ' + u_ret[:10] if not u_ok else 'does not zero the cache'}"))
    return sim_ok, skips


def fee_cache_confirm(rpc, pools, logs):
    """each pool's own cache-update events must all report 0, and a read-back must show the cache at 0"""
    events = {}
    for l in logs:
        if l["topics"] and l["topics"][0] in FEE_EVENTS:
            events.setdefault(l["address"].lower(), []).append(int(l["data"][2:66] if l["data"].startswith("0x") else l["data"][:64], 16))
    zeroed = fee_cache_zeroed(rpc, pools)
    return {p: bool(events.get(p)) and not any(events[p]) and zeroed.get(p, False) for p in pools}


V3_RECOVERY_EVENT = "0xc2354cc2f78ea57777e55ddd43a7f22b112ce98868596880edaeb22b4f9c73a9"  # PoolRecoveryModeStateChanged(address indexed,bool)


def v3_recovery_state(rpc, pools):
    """{pool: (paused, in_recovery)} from the v3 Vault"""
    items = []
    for p in pools:
        items += [(V3_VAULT, "0x15e32046" + p[2:].lower().rjust(64, "0")), (V3_VAULT, "0xbe7d628a" + p[2:].lower().rjust(64, "0"))]
    r = eth_calls(rpc, items)
    return {p: (bool(int(r[2 * i][2:66], 16)) if r[2 * i] else None, bool(int(r[2 * i + 1][2:66], 16)) if r[2 * i + 1] else None)
            for i, p in enumerate(pools)}


def v3_recovery_plan(rpc, rows):
    """v3-enable-recovery-mode is permissionless while the pool is paused; unpaused pools would need a governance role."""
    state = v3_recovery_state(rpc, list(rows))
    todo, skips = [], []
    for p, (paused, in_recovery) in state.items():
        if in_recovery:
            skips.append((p, "already in recovery mode"))
        elif not paused:
            skips.append((p, "not paused: enabling recovery mode would need a governance role"))
        else:
            todo.append((p, V3_VAULT, "0xdc3f574e" + p[2:].lower().rjust(64, "0")))
    sim_ok = []
    for i in range(0, len(todo), 40):
        chunk = todo[i:i + 40]
        for (p, to, data), (ok, ret) in zip(chunk, aggregate3_sim(rpc, [(to, data) for _, to, data in chunk])):
            if ok:
                sim_ok.append((p, to, data))
            else:
                skips.append((p, f"simulated enableRecoveryMode reverts {ret[:10]}"))
    return sim_ok, skips


def v3_recovery_confirm(rpc, pools, logs):
    """the Vault must emit PoolRecoveryModeStateChanged(pool, true) for each pool, and a read-back must show it on"""
    enabled = {"0x" + l["topics"][1][-40:].lower() for l in logs
               if len(l["topics"]) > 1 and l["topics"][0] == V3_RECOVERY_EVENT and int((l["data"][2:66] if l["data"].startswith("0x") else l["data"][:64]) or "0", 16) == 1}
    state = v3_recovery_state(rpc, pools)
    return {p: p in enabled and bool(state[p][1]) for p in pools}


def run_batch_chain(chain, action, args, account, rpc, fork):
    """Batched permissionless actions: live plan + simulation, then Multicall3 batches; every pool confirmed individually."""
    act = ACTIONS[action]
    stats = {"sent": 0, "skipped": 0, "failed": 0}
    rows = {r["pool"].lower(): r for r in read_pools(chain, action)}
    bal = int(cast("balance", EOA, "--rpc-url", rpc).stdout.strip()) / 1e18
    print(f"== {chain} [{action}] {len(rows)} pools in csv | EOA balance {bal:.6f} native | {'FORK' if fork else 'DRY-RUN' if args.dry_run else 'LIVE'}")
    todo, skips = act["plan"](rpc, rows)
    for p, why in skips:
        stats["skipped"] += 1
        print(f"  skip {p} {rows[p].get('name', '')[:30]} ({why})")
    if args.limit:
        todo = todo[:args.limit]
    print(f"   {chain}: {len(todo)} pools to act on in batches of up to {args.batch_size}")
    for i in range(0, len(todo), args.batch_size):
        chunk = todo[i:i + args.batch_size]
        calls = [(to, data) for _, to, data in chunk]
        data = aggregate3_data(calls)
        try:
            gas = aggregate3_gas(rpc, calls)
        except RuntimeError as e:
            stats["failed"] += len(chunk)
            print(f"  FAIL batch {i // args.batch_size + 1}: {e}"[:300])
            if not args.keep_going:
                raise SystemExit(f"stopping: a pool in batch {i // args.batch_size + 1} no longer simulates cleanly ({chain}); re-run to re-plan")
            continue
        if args.dry_run:
            print(f"  ok   simulate batch {i // args.batch_size + 1}: {len(chunk)} pools, gas limit {gas}")
            continue
        err = ""
        if fork:
            r = cast("send", MULTICALL3, data, "--rpc-url", rpc, "--json", "--from", EOA, "--unlocked", "--gas-limit", str(gas),
                     *(["--legacy"] if args.legacy else []), check=False)
            receipt = json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else {}
            err = r.stderr.strip()[-200:]
        else:
            try:
                receipt = send_signed(account, rpc, MULTICALL3, None, None, args.legacy, data=data, gas=gas)
            except Exception as e:
                receipt, err = {}, str(e)[-200:]
        ok = receipt.get("status") in ("0x1", 1)
        tx = receipt.get("transactionHash", "")
        pools = [p for p, _, _ in chunk]
        done = {}
        for attempt in range(6 if ok else 0):
            # load-balanced RPC nodes can lag the node that served the receipt; retry the read-back
            done = act["confirm"](rpc, pools, receipt.get("logs", []))
            if all(done.values()):
                break
            time.sleep(2 + 2 * attempt)
        print(f"  {'sent' if ok else 'FAIL'} batch {i // args.batch_size + 1}: {len(chunk)} pools {tx} gas {receipt.get('gasUsed', '')} {'' if ok else err}")
        for p in pools:
            confirmed = ok and done.get(p, False)
            stats["sent" if confirmed else "failed"] += 1
            if ok and not confirmed:
                print(f"    unconfirmed {p} {rows[p].get('name', '')[:30]}")
            if not fork:
                log_sent(chain, action, {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "pool": p,
                                         "name": rows[p].get("name", ""), "tx": tx, "status": "ok" if ok else "failed",
                                         "block": int(receipt.get("blockNumber", "0x0"), 16) if receipt else "", "done_after": confirmed})
        if not ok and not args.keep_going:
            raise SystemExit(f"stopping on failed batch ({chain}); re-run with --keep-going to continue past failures")
    print(f"   {chain}: {stats}")
    return stats


def run_chain(chain, action, args, account):
    url = f"https://lb.drpc.org/ogrpc?network={DRPC[chain]}&dkey={os.environ['DRPC_KEY']}"
    fork = start_fork(url) if args.fork else None
    rpc = fork[1] if fork else url
    act = ACTIONS[action]
    stats = {"sent": 0, "skipped": 0, "failed": 0}
    if act.get("batch"):
        try:
            return run_batch_chain(chain, action, args, account, rpc, fork)
        finally:
            if fork:
                fork[0].terminate()
    try:
        pools = read_pools(chain, action)
        bal = int(cast("balance", EOA, "--rpc-url", rpc).stdout.strip()) / 1e18
        print(f"== {chain} [{action}] {len(pools)} pools in csv | EOA balance {bal:.6f} native | {'FORK' if fork else 'DRY-RUN' if args.dry_run else 'LIVE'}")
        todo = 0
        for row in pools:
            if args.limit and todo >= args.limit:
                break
            pool = row["pool"]
            why = act.get("row_skip", lambda r: None)(row)
            if why:
                stats["skipped"] += 1
                print(f"  skip {pool} ({why})")
                continue
            needed, why = act["needed"](rpc, pool)
            if not needed:
                stats["skipped"] += 1
                print(f"  skip {pool} ({why})")
                continue
            todo += 1
            print(f"  [{datetime.now(timezone.utc).strftime('%H:%M:%S')}] #{todo} {pool} {row.get('name', '')[:30]}: needed, simulating", flush=True)
            to, sig, call_args = act["call"](pool)
            sim = cast("call", to, sig, *call_args, "--from", EOA, "--rpc-url", rpc, check=False)
            if sim.returncode:
                stats["failed"] += 1
                print(f"  FAIL simulate {pool} {row.get('name', '')}: {sim.stderr.strip()[-200:]}")
                continue
            if args.dry_run:
                print(f"  ok   simulate {pool} {row.get('name', '')}")
                continue
            err = ""
            if fork:
                send = ["send", to, sig, *call_args, "--rpc-url", rpc, "--json", "--from", EOA, "--unlocked"]
                r = cast(*send, *(["--legacy"] if args.legacy else []), check=False)
                receipt = json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else {}
                err = r.stderr.strip()[-200:]
            else:
                for attempt in range(10):
                    try:
                        receipt, err = send_signed(account, rpc, to, sig, call_args, args.legacy), ""
                        break
                    except Exception as e:
                        receipt, err = {}, str(e)[-200:]
                        # HyperEVM caps submitted txs per address by gas spent so far; the budget frees up as earlier txs land.
                        # It reports this as "Rate limited" or, after a while, as a generic "Unable to send transaction".
                        if "Rate limited" not in err and "Unable to send transaction" not in err:
                            break
                        print(f"  send rejected on {chain} ({err[:60]}), waiting {15 * (attempt + 1)}s before retrying {pool}")
                        time.sleep(15 * (attempt + 1))
                        if not act["needed"](rpc, pool)[0]:
                            # the rejected submission went through after all: don't send it twice
                            receipt, err = {"status": 1, "transactionHash": "(landed despite send error)", "blockNumber": "0x0"}, ""
                            break
            ok = receipt.get("status") in ("0x1", 1)
            done = False
            if ok:
                log("receipt ok, confirming state change")
            for attempt in range(6 if ok else 0):
                # load-balanced RPC nodes can lag the node that served the receipt; retry before calling it a failure
                done = act["done"](rpc, pool)
                if done:
                    break
                time.sleep(2 + 2 * attempt)
            stats["sent" if ok and done else "failed"] += 1
            tx = receipt.get("transactionHash", "")
            print(f"  {'sent' if ok and done else 'FAIL'} {pool} {row.get('name', '')} {tx} {'' if ok else err}", flush=True)
            if not fork:
                log_sent(chain, action, {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "pool": pool,
                                         "name": row.get("name", ""), "tx": tx, "status": "ok" if ok else "failed",
                                         "block": int(receipt.get("blockNumber", "0x0"), 16) if receipt else "",
                                         "done_after": done})
            if not ok and not args.keep_going:
                raise SystemExit(f"stopping on failure ({chain} {pool}); re-run with --keep-going to continue past failures")
    finally:
        if fork:
            fork[0].terminate()
    print(f"   {chain}: {stats}")
    return stats


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("action", choices=sorted(ACTIONS))
    p.add_argument("--chains", required=True, help="comma separated, or 'all'")
    p.add_argument("--limit", type=int, default=0, help="max pools to act on per chain (0 = all)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--fork", action="store_true")
    p.add_argument("--legacy", action="store_true", help="send legacy (non EIP-1559) txs")
    p.add_argument("--keep-going", action="store_true", help="continue past failed txs instead of stopping")
    p.add_argument("--batch-size", type=int, default=40, help="pools per Multicall3 tx for batched actions")
    p.add_argument("--allow-uncollectable-fees", action="store_true",
                   help="v2-enable-recovery-mode: also act on pools whose non-zero fee cache can't be updated (fees uncollectable)")
    p.add_argument("--min-tip-gwei", type=float, default=0.02,
                   help="floor for the priority fee; the tip is otherwise the median p25 tip of the last 10 blocks")
    p.add_argument("--max-base-fee-gwei", type=float, default=0.0,
                   help="wait before each tx until the base fee is at or below this (0 = no limit)")
    p.add_argument("--bump-after", type=int, default=60, help="seconds a tx may stay pending before it is re-sent with 1.5x fees")
    args = p.parse_args()
    global ALLOW_UNCOLLECTABLE, MIN_TIP_GWEI, BUMP_AFTER, MAX_BASE_FEE_GWEI
    ALLOW_UNCOLLECTABLE = args.allow_uncollectable_fees
    MIN_TIP_GWEI, BUMP_AFTER, MAX_BASE_FEE_GWEI = args.min_tip_gwei, args.bump_after, args.max_base_fee_gwei
    chains = sorted(set(DRPC) - EXPLICIT_ONLY) if args.chains == "all" else args.chains.split(",")
    unknown = set(chains) - set(DRPC)
    if unknown:
        sys.exit(f"unknown chains: {sorted(unknown)}")

    account = None
    if not args.dry_run and not args.fork:
        account = load_signer()
        if account.address.lower() != EOA.lower():
            sys.exit(f"keystore decrypts to {account.address}, not the granted EOA {EOA}; aborting")
        if input(f"LIVE: {args.action} on {','.join(chains)} (limit {args.limit or 'none'}) from {account.address}. type 'yes': ") != "yes":
            sys.exit("aborted")

    total = {"sent": 0, "skipped": 0, "failed": 0}
    for chain in chains:
        for k, v in run_chain(chain, args.action, args, account).items():
            total[k] += v
    print(f"TOTAL {total}")


if __name__ == "__main__":
    main()
