"""Plan and issue quota-bound amendment batches for one subscriber audience.

A batch is a rolling set of notices for a single channel and audience.  Each
notice is selected from the same candidate pool the online recall uses, so a
notice is only sent when the source still passes the original eligibility
checks (sector, publication window, materiality, publisher control).  Within
the quota the batch prefers the group of not-yet-notified contracts that
covers the most subscribed topics; equal coverage is broken by the sum of the
original per-topic scores.  A contract receives at most one notice.

Notices that were already issued keep their slot.  After a correction their
contribution to topic coverage shrinks to the original hit topics that still
hold for the current revision; the remaining slots are re-planned against the
coverage that survives.  Issuance and correction share one write transaction,
so the first one to commit is the one the other observes: an issuance only
ever sends the selection that is current inside its own transaction.  Retries
by client reference return the original receipts, and the status action
re-reads those receipts together with the current coverage.
"""
import itertools
import json
import math
import secrets

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import amendment_recall as recall, bulletins as collection, notice_rules as policy
from . import publisher_access as constraints

COMBINATION_BUDGET = 250_000


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS notice_batch(
            batch TEXT PRIMARY KEY,
            channel TEXT NOT NULL,
            client TEXT NOT NULL,
            client_ref TEXT NOT NULL,
            audience TEXT NOT NULL,
            sector TEXT NOT NULL,
            topics TEXT NOT NULL,
            quota INTEGER NOT NULL,
            day TEXT NOT NULL,
            route TEXT NOT NULL,
            input_digest TEXT NOT NULL,
            result TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(channel,client,client_ref)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS batch_notice(
            receipt TEXT PRIMARY KEY,
            batch TEXT NOT NULL,
            channel TEXT NOT NULL,
            key TEXT NOT NULL,
            reference TEXT NOT NULL,
            revision INTEGER NOT NULL,
            audience TEXT NOT NULL,
            sector TEXT NOT NULL,
            day TEXT NOT NULL,
            topics TEXT NOT NULL,
            versions TEXT NOT NULL,
            result TEXT NOT NULL,
            cancelled INTEGER NOT NULL DEFAULT 0 CHECK(cancelled IN (0,1)),
            FOREIGN KEY(batch) REFERENCES notice_batch(batch)
        )
    """)
    db.execute(
        "CREATE INDEX IF NOT EXISTS batch_notice_scope "
        "ON batch_notice(channel,audience,cancelled)"
    )


def route_of(data):
    route = data.get("route", "daily")
    if route not in ("daily", "priority"):
        raise ValueError("route must be daily or priority")
    return route


def is_batch(data):
    """Recognise a batch issuance payload without disturbing single dispatch."""
    if not isinstance(data, dict):
        return False
    if any(name in data for name in ("quota", "slots", "selection", "keys", "tokens")):
        return True
    criteria = data.get("criteria")
    if isinstance(criteria, dict):
        if "topics" in criteria or "subscriptions" in criteria:
            return True
        if isinstance(criteria.get("topic"), list):
            return True
    return isinstance(data.get("topics"), list) or isinstance(data.get("subscriptions"), list)


def requested_topics(data):
    for source in (data, data.get("criteria")):
        if not isinstance(source, dict):
            continue
        for name in ("topics", "subscriptions"):
            if name in source:
                return source[name]
    criteria = data.get("criteria")
    if isinstance(criteria, dict):
        topic = criteria.get("topic")
        if isinstance(topic, list):
            return topic
        if topic is not None:
            return [topic]
    return None


def raw_fields(data):
    """Shape the request independently of the active policy vocabulary.

    Retries must be recognisable even after a newer policy retires a topic, so
    the idempotency digest uses these structural fields rather than the
    policy-filtered scope.
    """
    criteria = data.get("criteria", data)
    if not isinstance(criteria, dict):
        raise ValueError("criteria must be an object")
    raw = requested_topics(data)
    if not isinstance(raw, list) or not 1 <= len(raw) <= 50:
        raise ValueError("topics must list 1–50 subscription topics")
    return {"topics": raw,
            "sector": criteria.get("sector"),
            "audience": criteria.get("audience")}


def fields_of(data, settings, strict=True):
    criteria = data.get("criteria", data)
    if not isinstance(criteria, dict):
        raise ValueError("criteria must be an object")
    raw = requested_topics(data)
    if not isinstance(raw, list) or not 1 <= len(raw) <= 50:
        raise ValueError("topics must list 1–50 subscription topics")
    topics = []
    for item in raw:
        if strict:
            topics.append(constraints.choice(item, "topic", settings["vocabulary"]))
        elif isinstance(item, str) and item in settings["vocabulary"]:
            topics.append(item)
    if strict:
        sector = constraints.choice(criteria["sector"], "sector", settings["sectors"])
    else:
        sector = criteria.get("sector")
    return {"topics": sorted(set(topics)),
            "sector": sector,
            "audience": policy.channel_of({"channel": criteria["audience"]})}


def scope_of(db, data, strict=True):
    channel = policy.channel_of(data)
    day = policy.day_of(data["day"])
    return scope_for(db, channel, day, data, strict)


def scope_for(db, channel, day, data, strict=True):
    active = policy.current(db, channel, day)
    fields = fields_of(data, active["settings"], strict)
    if strict and not fields["topics"]:
        raise ValueError("topics must list 1–50 subscription topics")
    return {"channel": channel, "day": day, "active": active,
            "settings": active["settings"]} | fields


def quota_of(data, maximum=200):
    return constraints.integer(data["quota"], "quota", 1, maximum)


def topic_set(topics):
    return frozenset(topic for topic in topics)


def legacy_held(db, scope):
    """Recover notices issued through the single-amendment action.

    Their stored query names one subscription topic and one sector.  The score
    is rebuilt from the immutable revision and the policy that was effective
    on the issue day, so later corrections cannot rewrite what was originally
    hit.  A notice only occupies a slot in the scope it was sent for.
    """
    rows = db.execute(
        "SELECT * FROM issuance WHERE channel=? AND cancelled=0 ORDER BY rowid",
        (scope["channel"],),
    ).fetchall()
    held = []
    for row in rows:
        try:
            query = json.loads(row["query"])
            criteria = query["criteria"]
            audience = policy.channel_of({"channel": criteria["audience"]})
            if audience != scope["audience"] or criteria["sector"] != scope["sector"]:
                continue
        except (ValueError, KeyError, TypeError):
            continue
        notice = {"reference": row["key"], "key": row["key"], "revision": None,
                  "source": "issuance", "batch": None, "receipt": row["receipt"],
                  "topics": []}
        try:
            issue_day = policy.day_of(query["day"])
            revision = json.loads(row["result"])["versions"]["revision"]
            notice["reference"] = json.loads(row["result"])["dispatch"]["reference"]
            notice["revision"] = revision
            source = db.execute(
                "SELECT data FROM source_revision WHERE channel=? AND key=? AND revision=?",
                (scope["channel"], row["key"], revision),
            ).fetchone()
            if source is None:
                raise ValueError("revision is no longer stored")
            settings = policy.current(db, scope["channel"], issue_day)["settings"]
            rating = recall.hit(json.loads(source["data"]), criteria["topic"],
                                issue_day, settings)
            if rating is not None:
                notice["topics"] = [{"topic": criteria["topic"],
                                     "score": round(rating[0], 12)}]
        except (ServiceError, ValueError, KeyError, TypeError):
            # A notice whose query cannot be reconstructed still keeps its
            # slot and contract; it simply contributes no coverage.
            pass
        held.append(notice)
    return held


def stored_held(db, scope):
    rows = db.execute(
        "SELECT * FROM batch_notice WHERE channel=? AND audience=? AND sector=? "
        "AND cancelled=0 ORDER BY rowid",
        (scope["channel"], scope["audience"], scope["sector"]),
    ).fetchall()
    return [{
        "reference": row["reference"], "key": row["key"], "revision": row["revision"],
        "source": "batch", "batch": row["batch"], "receipt": row["receipt"],
        "topics": json.loads(row["topics"]),
    } for row in rows]


def gather_held(db, scope):
    """Group every already-issued notice by contract, validating its topics.

    A held notice always keeps its slot and contract.  Only the original hit
    topics that still match the current head revision and current policy count
    towards coverage.
    """
    notices = stored_held(db, scope) + legacy_held(db, scope)
    groups = {}
    cache = {}
    for notice in notices:
        reference = notice["reference"]
        entry = groups.setdefault(reference, {
            "reference": reference, "keys": [], "receipts": [],
            "topics": [], "valid_topics": [],
        })
        entry["keys"].append(notice["key"])
        entry["receipts"].append(notice["receipt"])
        if notice["key"] not in cache:
            cache[notice["key"]] = valid_topics(db, scope, notice["key"])
        for original in notice["topics"]:
            entry["topics"].append(original)
            topic = original["topic"]
            if not isinstance(topic, str) or topic not in scope["topics"]:
                continue
            if topic in cache[notice["key"]]:
                entry["valid_topics"].append({"topic": topic, "score": original["score"]})
    result = []
    for entry in groups.values():
        seen = {}
        for topic in entry["valid_topics"]:
            seen.setdefault(topic["topic"], topic["score"])
        entry["valid_topics"] = [{"topic": topic, "score": seen[topic]}
                                 for topic in sorted(seen)]
        entry["occupied"] = 1
        result.append(entry)
    result.sort(key=lambda entry: entry["reference"])
    return result


def valid_topics(db, scope, key):
    """Return the subscribed topics the current head still hits for a contract."""
    row = collection.get_head(db, scope["channel"], key)
    if row is None or not row["active"]:
        return set()
    record = collection.hydrate(row)
    if record["data"]["sector"] != scope["sector"]:
        return set()
    control = constraints.eligibility(
        db, scope["channel"], record,
        {"day": scope["day"], "audience": scope["audience"]},
    )
    if not control["eligible"]:
        return set()
    valid = set()
    for topic in scope["topics"]:
        evidence = recall.hit(record["data"], topic, scope["day"], scope["settings"])
        if evidence is not None:
            valid.add(topic)
    return valid


def candidates(db, scope, held_references):
    """Build the current candidate pool under the original eligibility rules."""
    hits = []
    excluded = []
    for record in collection.active_records(db, scope["channel"]):
        data = record["data"]
        reference = data["reference"]
        if data["sector"] != scope["sector"]:
            excluded.append({"key": record["key"], "reason": "not_recalled"})
            continue
        if reference in held_references:
            excluded.append({"key": record["key"], "reason": "contract_already_dispatched"})
            continue
        matched = []
        for topic in scope["topics"]:
            evidence = recall.hit(data, topic, scope["day"], scope["settings"])
            if evidence is None:
                continue
            score, proof = evidence
            if not math.isfinite(score):
                raise ValueError("Candidate score must be finite")
            matched.append({"topic": topic, "score": round(score, 12), "proof": proof})
        if not matched:
            excluded.append({"key": record["key"], "reason": "not_recalled"})
            continue
        control = constraints.eligibility(
            db, scope["channel"], record,
            {"day": scope["day"], "audience": scope["audience"]},
        )
        if not control["eligible"]:
            excluded.append({"key": record["key"], "reason": control["reason"]})
            continue
        hits.append({"key": record["key"], "reference": reference,
                     "revision": record["revision"], "checksum": record["checksum"],
                     "control_version": control["control_version"],
                     "control_digest": control["control_digest"],
                     "topics": matched, "topic_set": topic_set(
                         [item["topic"] for item in matched]),
                     "coverage": len(matched),
                     "score_sum": round(sum(item["score"] for item in matched), 12)})

    # One notice per contract: keep the strongest record for a reference.
    best = {}
    for hit in hits:
        current = best.get(hit["reference"])
        if current is None or rank(hit) < rank(current):
            if current is not None:
                excluded.append({"key": current["key"], "reason": "same_contract"})
            best[hit["reference"]] = hit
        else:
            excluded.append({"key": hit["key"], "reason": "same_contract"})
    pool = sorted(best.values(), key=lambda hit: (rank(hit), hit["key"]))
    return pool, excluded


def rank(hit):
    return (-hit["coverage"], -hit["score_sum"], hit["key"])


def selection_value(group, held_topics):
    covered = set(held_topics)
    score = 0.0
    for hit in group:
        covered |= hit["topic_set"]
        score += hit["score_sum"]
    keys = tuple(sorted(hit["key"] for hit in group))
    return len(covered), round(score, 12), keys


def better(left, right, held_topics):
    """Compare two candidate groups; True when left should replace right.

    Coverage dominates, the sum of the original topic scores breaks the tie,
    and the lexicographically smallest key list keeps the choice deterministic.
    """
    if right is None:
        return True
    left_value = selection_value(left, held_topics)
    right_value = selection_value(right, held_topics)
    if left_value[:2] != right_value[:2]:
        return left_value[:2] > right_value[:2]
    return left_value[2] < right_value[2]


def choose(pool, remaining, held_topics):
    """Pick the group covering the most topics within the remaining slots."""
    if remaining <= 0 or not pool:
        return []
    size = min(remaining, len(pool))
    # Every additional notice adds a positive score and never removes a topic,
    # so an optimum always fills the available slots.
    combinations = math.comb(len(pool), size)
    if combinations <= COMBINATION_BUDGET:
        best = None
        for group in itertools.combinations(pool, size):
            if better(group, best, held_topics):
                best = group
        return list(best)

    # Large pools fall back to greedy marginal coverage with the same ordering.
    chosen = []
    covered = set(held_topics)
    available = list(pool)
    for _ in range(size):
        pick = min(available, key=lambda hit: (
            -len(hit["topic_set"] - covered), -hit["score_sum"], hit["key"]))
        available.remove(pick)
        chosen.append(pick)
        covered |= pick["topic_set"]
    return chosen


def token_of(scope, hit):
    return payload_hash({
        "policy": scope["active"]["digest"], "activation": scope["active"]["activation"],
        "channel": scope["channel"], "source": hit["checksum"],
        "revision": hit["revision"], "key": hit["key"],
        "control": hit["control_digest"], "generation": hit["control_version"],
        "query": {"day": scope["day"], "topics": scope["topics"],
                  "sector": scope["sector"], "audience": scope["audience"]},
        "topics": [{"topic": item["topic"], "score": item["score"],
                    "proof": item["proof"]} for item in hit["topics"]],
    })


def describe(scope, hit):
    return {"key": hit["key"], "reference": hit["reference"],
            "revision": hit["revision"], "control_version": hit["control_version"],
            "topics": [{"topic": item["topic"], "score": item["score"]}
                       for item in hit["topics"]],
            "coverage": hit["coverage"], "score_sum": hit["score_sum"],
            "token": token_of(scope, hit)}

def recompute(db, scope, quota):
    """Re-plan from the current state for an existing or prospective batch."""
    held = gather_held(db, scope)
    # A contract holds one slot however many notices reference it.
    occupied = len(held)
    held_topics = sorted({topic["topic"] for entry in held
                          for topic in entry["valid_topics"]})
    remaining = max(0, quota - occupied)
    pool, excluded = candidates(db, scope, {entry["reference"] for entry in held})
    selected = choose(pool, remaining, held_topics)
    selected.sort(key=lambda hit: hit["key"])
    return {"scope": scope, "quota": quota, "held": held,
            "held_topics": held_topics, "selected": selected,
            "excluded": excluded, "remaining": remaining}


def compute(db, data, strict=True):
    """Return the scope, held contracts, chosen hits and exclusions.

    The public plan and the issuance path share this computation, so a batch
    issued in one transaction is exactly the selection that was current there.
    """
    return recompute(db, scope_of(db, data, strict), quota_of(data))


def summary(state):
    scope, held, selected = state["scope"], state["held"], state["selected"]
    occupied = len(held)
    coverage = sorted(set(state["held_topics"]) | {
        item["topic"] for hit in selected for item in hit["topics"]})
    selection = payload_hash({
        "channel": scope["channel"], "day": scope["day"],
        "topics": scope["topics"], "sector": scope["sector"],
        "audience": scope["audience"], "quota": state["quota"],
        "policy": scope["active"]["digest"], "activation": scope["active"]["activation"],
        "occupied": occupied,
        "held": [{"reference": entry["reference"],
                  "topics": entry["valid_topics"]} for entry in held],
        "selected": [token_of(scope, hit) for hit in selected],
    })
    return {
        "channel": scope["channel"], "day": scope["day"],
        "audience": scope["audience"], "sector": scope["sector"],
        "topics": scope["topics"], "quota": state["quota"],
        "policy_version": scope["active"]["version"],
        "activation": scope["active"]["activation"],
        "occupied": occupied,
        "remaining": max(0, state["quota"] - len(selected) - occupied),
        "covered_topics": coverage,
        "held": [{key: entry[key] for key in
                  ("reference", "keys", "receipts", "topics", "valid_topics")}
                 | {"coverage": len(entry["valid_topics"])}
                 for entry in held],
        "selected": [describe(scope, hit) for hit in selected],
        "excluded_totals": dict(sorted(
            (reason, sum(1 for item in state["excluded"] if item["reason"] == reason))
            for reason in {item["reason"] for item in state["excluded"]}
        )),
        "selection": selection,
    }


def plan(db, data, strict=True):
    return summary(compute(db, data, strict))


def message_of(scope, hit, route):
    proofs = {item["topic"]: item["proof"] for item in hit["topics"]}
    proofs = sorted(proofs.items())
    proof = proofs[0][1]
    message = {"reference": hit["reference"], "notice_revision": hit["revision"],
               "headline": proof["headline"], "publisher": proof["issuer"],
               "audience": scope["audience"], "route": route,
               "posted": proof["posted"], "expires": proof["expires"],
               "topics": [topic for topic, _ in proofs]}
    message["checksum"] = payload_hash(message)
    return message


def receipt_of(row):
    return {"receipt": row["receipt"], "key": row["key"], "reference": row["reference"],
            "client": row["client"] if "client" in row.keys() else None,
            "client_ref": row["client_ref"] if "client_ref" in row.keys() else None,
            "batch": row["batch"], "issued_on": row["day"],
            "status": "cancelled" if row["cancelled"] else "issued",
            "topics": json.loads(row["topics"]), "versions": json.loads(row["versions"]),
            "result": json.loads(row["result"])}


def client_history(db, channel, client, day):
    rows = db.execute(
        "SELECT n.*, b.client AS client, b.client_ref AS client_ref "
        "FROM batch_notice n JOIN notice_batch b ON b.batch=n.batch "
        "WHERE n.channel=? AND b.client=? AND n.day<=? ORDER BY n.rowid DESC LIMIT 100",
        (channel, client, day),
    ).fetchall()
    return [receipt_of(row) for row in rows]


def find_batch(db, channel, data):
    if "batch" in data:
        batch = policy.version_of(data["batch"])
        row = db.execute("SELECT * FROM notice_batch WHERE batch=? AND channel=?",
                         (batch, channel)).fetchone()
    elif "receipt" in data:
        receipt = policy.version_of(data["receipt"])
        row = db.execute(
            "SELECT b.* FROM notice_batch b JOIN batch_notice n ON n.batch=b.batch "
            "WHERE n.receipt=? AND b.channel=?", (receipt, channel),
        ).fetchone()
    else:
        client = policy.version_of(data["client"])
        client_ref = policy.version_of(data["client_ref"])
        row = db.execute(
            "SELECT * FROM notice_batch WHERE channel=? AND client=? AND client_ref=?",
            (channel, client, client_ref),
        ).fetchone()
    if row is None:
        raise ServiceError(404, "batch_unknown", "No batch matches this reference")
    return row


def status(db, data):
    channel = policy.channel_of(data)
    batch_ref = {"batch": data["batch"]} if "batch" in data else data
    if "receipt" in data and "batch" not in data:
        batch_ref = {"receipt": data["receipt"]}
    row = find_batch(db, channel, batch_ref)
    day = policy.day_of(data["day"]) if "day" in data else row["day"]
    if day < row["day"]:
        raise ValueError("day cannot precede the batch date")
    criteria = {"topics": json.loads(row["topics"]), "sector": row["sector"],
                "audience": row["audience"]}
    scope = scope_for(db, channel, day, criteria, strict=False)
    state = recompute(db, scope, row["quota"])
    receipts = [receipt_of(notice) for notice in db.execute(
        "SELECT n.*, b.client AS client, b.client_ref AS client_ref "
        "FROM batch_notice n JOIN notice_batch b ON b.batch=n.batch "
        "WHERE n.batch=? AND n.channel=? ORDER BY n.rowid",
        (row["batch"], channel),
    )]
    current = summary(state)
    return {
        "batch": row["batch"], "channel": channel, "client": row["client"],
        "client_ref": row["client_ref"], "audience": row["audience"],
        "sector": row["sector"], "topics": json.loads(row["topics"]),
        "quota": row["quota"], "batch_day": row["day"], "day": day,
        "receipts": receipts,
        "current": current,
    }


def requested_keys(data):
    """Return the optional keys or tokens the caller wants to issue.

    They are only preferences: the action still sends the subset of them that
    is in the selection current at commit time, never a stale candidate.
    """
    keys = data.get("keys")
    tokens = data.get("tokens")
    if keys is not None:
        if not isinstance(keys, list) or not 1 <= len(keys) <= 200:
            raise ValueError("keys must list 1–200 source identifiers")
        return {"keys": {collection.key_of(key) for key in keys}}
    if tokens is not None:
        if not isinstance(tokens, list) or not 1 <= len(tokens) <= 200:
            raise ValueError("tokens must list 1–200 planning digests")
        for token in tokens:
            if not isinstance(token, str) or len(token) != 64:
                raise ValueError("tokens must be planning digests")
            int(token, 16)
        return {"tokens": set(tokens)}
    return {}


def apply_request(state, requested):
    if not requested:
        return state
    selected = state["selected"]
    if "keys" in requested:
        chosen = [hit for hit in selected if hit["key"] in requested["keys"]]
        missing = requested["keys"] - {hit["key"] for hit in selected}
    else:
        chosen = [hit for hit in selected
                  if token_of(state["scope"], hit) in requested["tokens"]]
        missing = requested["tokens"] - {token_of(state["scope"], hit) for hit in selected}
    return state | {"selected": chosen,
                    "requested_missing": sorted(missing)}


def cancel(db, channel, receipt):
    """Revoke one batch notice.  A revoked notice no longer holds a slot."""
    row = db.execute(
        "SELECT n.*, b.client AS client, b.client_ref AS client_ref "
        "FROM batch_notice n JOIN notice_batch b ON b.batch=n.batch "
        "WHERE n.receipt=? AND n.channel=?", (receipt, channel),
    ).fetchone()
    if row is None:
        raise ServiceError(404, "batch_unknown", "No batch notice carries this receipt")
    if not row["cancelled"]:
        db.execute("UPDATE batch_notice SET cancelled=1 WHERE receipt=?", (receipt,))
        row = db.execute(
            "SELECT n.*, b.client AS client, b.client_ref AS client_ref "
            "FROM batch_notice n JOIN notice_batch b ON b.batch=n.batch "
            "WHERE n.receipt=? AND n.channel=?", (receipt, channel),
        ).fetchone()
    return receipt_of(row)


def issue(db, data):
    channel = policy.channel_of(data)
    day = policy.day_of(data["day"])
    active = policy.current(db, channel, day)
    scope = scope_of(db, data)
    quota = quota_of(data)
    client = policy.version_of(data["client"])
    client_ref = policy.version_of(data["client_ref"])
    route = route_of(data)
    expected = data.get("selection")
    if expected is not None:
        if not isinstance(expected, str) or len(expected) != 64:
            raise ValueError("selection must be the planning digest")
        int(expected, 16)
    requested = requested_keys(data)
    reference_value = {name: sorted(values) for name, values in requested.items()}
    shape = raw_fields(data)
    digest = payload_hash({
        "channel": channel, "day": day,
        "topics": sorted(shape["topics"]), "sector": shape["sector"],
        "audience": shape["audience"],
        "quota": quota, "client": client, "client_ref": client_ref, "route": route,
        "selection": expected, "requested": reference_value,
    })
    existing = db.execute(
        "SELECT * FROM notice_batch WHERE channel=? AND client=? AND client_ref=?",
        (channel, client, client_ref),
    ).fetchone()
    if existing is not None:
        if existing["input_digest"] != digest:
            raise ServiceError(409, "reference_conflict",
                               "Client reference already describes another batch")
        return json.loads(existing["result"])

    state = compute(db, data)
    if expected is not None and expected != summary(state)["selection"]:
        raise ServiceError(409, "candidate_stale",
                           "Batch selection changed since it was planned")
    state = apply_request(state, requested)
    hits = state["selected"]
    scope = state["scope"]
    batch = secrets.token_hex(16)
    issued = []
    for hit in hits:
        receipt = secrets.token_hex(16)
        result = {"dispatch": message_of(scope, hit, route),
                  "versions": {"revision": hit["revision"],
                               "policy_version": active["version"],
                               "activation": active["activation"],
                               "control_version": hit["control_version"]}}
        issued.append({"receipt": receipt, "key": hit["key"],
                       "reference": hit["reference"], "revision": hit["revision"],
                       "topics": hit["topics"], "result": result})
    occupied = len(state["held"]) + len(issued)
    if issued:
        status_value = "issued"
    elif state["remaining"] == 0:
        status_value = "full"
    else:
        status_value = "empty"
    body = {
        "batch": batch, "channel": channel, "client": client, "client_ref": client_ref,
        "audience": scope["audience"], "sector": scope["sector"],
        "topics": scope["topics"], "quota": quota, "day": day, "route": route,
        "status": status_value,
        "issued": [{"receipt": entry["receipt"], "key": entry["key"],
                    "reference": entry["reference"], "revision": entry["revision"],
                    "topics": [{"topic": item["topic"], "score": item["score"]}
                               for item in entry["topics"]],
                    "result": entry["result"]}
                   for entry in issued],
        "occupied": occupied, "remaining": max(0, quota - occupied),
        "covered_topics": summary(state)["covered_topics"],
        "skipped": state.get("requested_missing", []),
        "policy_version": active["version"], "activation": active["activation"],
    }
    encoded = encode(body)
    db.execute(
        "INSERT INTO notice_batch(batch,channel,client,client_ref,audience,sector,topics,"
        "quota,day,route,input_digest,result) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (batch, channel, client, client_ref, scope["audience"], scope["sector"],
         encode(scope["topics"]), quota, day, route, digest, encoded),
    )
    for entry in issued:
        db.execute(
            "INSERT INTO batch_notice(receipt,batch,channel,key,reference,revision,"
            "audience,sector,day,topics,versions,result) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (entry["receipt"], batch, channel, entry["key"], entry["reference"],
             entry["revision"], scope["audience"], scope["sector"], day,
             encode(entry["topics"]), encode(entry["result"]["versions"]),
             encode(entry["result"])),
        )
    return json.loads(encoded)
