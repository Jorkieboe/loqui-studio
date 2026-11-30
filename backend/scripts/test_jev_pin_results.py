import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# ==============================================================================
# 1. PASTE YOUR TEST DATA HERE
# ==============================================================================

ASSISTANT_RESPONSE = """
Dan zou ik Foodhall Breda doen: meerdere keukens onder één dak, dus er zit vast iets stevigs tussen. Ik ga daar graag heen omdat het lekker informeel is—geen stijve restauranttafel waar je een vette hap met mes en vork moet ontleden.
"""

CHUNKS = [
    {
        "id": "39a7f51f-3c6a-41b2-95c7-de362b83c69f",
        "title": "FoodHall breda",
        "text": "Waar smaak steeds wordt geprikkeld Foodhall Breda is een ontmoetingsplek en een echte ‘place-to-be’, waar je met vrienden, familie of collega’s kunt eten, borrelen en socializen. Een sfeervolle, dynamische uitgaansgelegenheid zonder het formele karakter van een restaurant. Een plek waar je in een easy-going, ontspannen sfeer kunt genieten van al het lekkers dat onze keukens en de bar/cocktailbar te bieden hebben! Foodhall Breda heeft iets voor ieder budget en gelegenheid. En natuurlijk voor iedere smaak. Onder één dak vind je vele keukens met een grote variatie aan gerechten en drankjes uit de verschillende windstreken.",
        "lat": 51.5889,
        "lng": 4.7797,
    },
    {
        "id": "5346bfa7-7760-4762-ae1c-19c88d3d2046",
        "title": "Latour",
        "text": "Bij Latour kun je heerlijke kazen, vleeswaren en wijnen halen, maar wist je dat je hier ook kunt lunchen. Je broodje wordt vers bereid en ondertussen kun jij in het gezellige restaurant bijkletsen met je vrienden. Zijn jullie op pad en heb je eigenlijk geen tijd om plaats te nemen? Latour heeft ook een afhaalloket! Bestel je broodje en loop verder de stad in!? Altijd als mijn ouders Breda komen bezoeken gaan we langs bij Latour. Heerlijk eten en een leuk sfeer! - Cato Veemarktstraat 31",
        "lat": 51.5896,
        "lng": 4.7712,
    },
    {
        "id": "f3ec2326-e07c-40d9-87e7-36c049aedd3c",
        "title": "DOK19",
        "text": "Misschien denk je bij DOK19 alleen aan verschillende soorten biertjes en de sportwedstrijden die worden uitgezonden, maar DOK19 heeft ook een uitgebreide en diverse lunchkaart! Van verschillende sandwiches en burgers tot heerlijke pinsa's, bij DOK zit je sowieso goed voor een gezellige en lekkere lunch! Mijn vrienden en ik komen graag bij DOK voor een biertje en een goede lunch, al helemaal wanneer het zonnetje schijnt op hun terras! - Oliver Haven 19",
        "lat": 51.5877,
        "lng": 4.7728,
    },
    {
        "id": "124c28c9-23b3-4986-9ae2-a8022f46da35",
        "title": "Veemarktplein",
        "text": "Voor de fijnproevers onder ons is Veemarktplein dé hotspot voor een goede lunch! Ze werken nauw samen met de omliggende delicatessenzaken en daardoor vind je overheerlijke gerechten op hun menukaart. Denk aan heerlijke kazen, oesters, maar ook verschillende vlees en vega gerechten! Genieten maar! Super lekker eten en erg vriendelijk personeel! - Aaf Veemarktstraat 42",
        "lat": 51.5902,
        "lng": 4.7753,
    },
]

# Scoring thresholds (0 - 100)
MIN_SCORE = 45       # Below this = banter / not actually mentioned
WINNER_MARGIN = 20   # If (best - second) >= MARGIN -> pick 1 single winner
MAX_PINS = 3         # Cap when multiple chunks tie / are close

# Used only when running with `--mock`
MOCK_SCORES = {
    "39a7f51f-3c6a-41b2-95c7-de362b83c69f": 95,
    "5346bfa7-7760-4762-ae1c-19c88d3d2046": 0,
    "f3ec2326-e07c-40d9-87e7-36c049aedd3c": 25,
    "124c28c9-23b3-4986-9ae2-a8022f46da35": 0,
}

# ==============================================================================
# 2. CONFIG & ENV LOADING (mirrors intent_dispatcher.py)
# ==============================================================================

SCRIPT_DIR = Path(__file__).resolve().parent
BACKEND_DIR = SCRIPT_DIR.parent
ROOT_DIR = BACKEND_DIR.parent
CONFIG_PATH = BACKEND_DIR / "config.json"


def load_env_files() -> None:
    for env_path in (ROOT_DIR / ".env", BACKEND_DIR / ".env"):
        if not env_path.is_file():
            continue
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


def load_jev_config() -> Dict[str, Any]:
    cfg: Dict[str, Any] = {
        "api_url": "https://api.typesafe.ai/v1/systemone",
        "model": "jev-latest",
        "state_key": "state",
        "schema_key": "questions",
        "auth_header": "Authorization",
        "auth_prefix": "Bearer ",
        "timeout": 15,
    }
    if CONFIG_PATH.is_file():
        with CONFIG_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data.get("jev"), dict):
                cfg.update(data["jev"])

    if os.environ.get("JEV_API_URL"):
        cfg["api_url"] = os.environ["JEV_API_URL"]
    if os.environ.get("JEV_MODEL"):
        cfg["model"] = os.environ["JEV_MODEL"]
    if os.environ.get("JEV_STATE_KEY"):
        cfg["state_key"] = os.environ["JEV_STATE_KEY"]
    if os.environ.get("JEV_SCHEMA_KEY") is not None:
        cfg["schema_key"] = os.environ["JEV_SCHEMA_KEY"]
    return cfg


# ==============================================================================
# 3. JEV SCHEMA, STATE & CALL (aligned with intent_dispatcher.py)
# ==============================================================================

SCORE_CRITERIA: Dict[str, Tuple[float, str]] = {
    "0_not_mentioned": (
        0.0,
        "Not mentioned, recommended, or implied at all in the assistant response.",
    ),
    "25_weak": (
        25.0,
        "Same city or general topic (e.g. food/lunch), but the assistant is NOT recommending or describing this specific candidate.",
    ),
    "50_partial": (
        50.0,
        "Indirectly or partially matches details in the assistant response, possibly alongside other candidates.",
    ),
    "75_strong": (
        75.0,
        "Strongly likely to be the candidate the assistant is recommending or describing based on matching details, even if unnamed.",
    ),
    "95_explicit": (
        95.0,
        "Explicitly named or unmistakably the exact place/event the assistant is recommending.",
    ),
}


def build_pin_state(response_text: str, chunks: List[Dict[str, Any]]) -> str:
    candidate_blocks = []
    for i, c in enumerate(chunks):
        title = c.get("title", c["id"])
        text = (c.get("text") or "").strip()
        candidate_blocks.append(f"[chunk_{i}] {title}\n{text}")

    return (
        f"Assistant response:\n{response_text.strip()}\n\n"
        f"Candidate chunks:\n" + "\n\n".join(candidate_blocks)
    )


def build_jev_scoring_schema(
    chunks: List[Dict[str, Any]],
) -> Tuple[Dict[str, Any], Dict[str, str]]:
    criteria_descriptions = {k: desc for k, (_, desc) in SCORE_CRITERIA.items()}
    schema: Dict[str, Any] = {}
    key_to_chunk_id: Dict[str, str] = {}

    for i, c in enumerate(chunks):
        q_key = f"chunk_{i}"
        title = c.get("title", c["id"])
        key_to_chunk_id[q_key] = c["id"]
        schema[q_key] = {
            "type": "choice",
            "instructions": (
                f"How strongly does the assistant response recommend or describe "
                f"candidate [chunk_{i}] ({title})?"
            ),
            "criteria": criteria_descriptions,
        }

    return schema, key_to_chunk_id


def call_jev_decision(
    state: str,
    jev_schema: Dict[str, Any],
    api_key: str,
    jev_cfg: Dict[str, Any],
) -> Tuple[Any, float]:
    api_url = (jev_cfg.get("api_url") or "").strip()
    model = jev_cfg.get("model", "jev-latest")
    state_key = jev_cfg.get("state_key", "state")
    schema_key = jev_cfg.get("schema_key", "questions")
    auth_header = jev_cfg.get("auth_header", "Authorization")
    auth_prefix = jev_cfg.get("auth_prefix", "Bearer ")
    timeout = int(jev_cfg.get("timeout", 15))

    if schema_key:
        payload = {"model": model, state_key: state, schema_key: jev_schema}
    else:
        payload = {"model": model, state_key: state, **jev_schema}

    data = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        auth_header: f"{auth_prefix}{api_key}",
    }
    req = urllib.request.Request(api_url, data=data, headers=headers, method="POST")

    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw_body = response.read().decode("utf-8")
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return json.loads(raw_body), elapsed_ms
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8")
        except Exception:
            pass
        raise RuntimeError(f"Jev API HTTP {e.code}: {err_body or e.reason}") from e
    except Exception as e:
        raise RuntimeError(f"Jev API request failed: {e}") from e


def extract_jev_selected_option(response_data: Any, choice_key: str) -> Optional[str]:
    if not isinstance(response_data, dict):
        return None

    candidates = [
        response_data.get(choice_key),
        response_data.get("answers", {}).get(choice_key) if isinstance(response_data.get("answers"), dict) else None,
        response_data.get("results", {}).get(choice_key) if isinstance(response_data.get("results"), dict) else None,
        response_data.get("result", {}).get(choice_key) if isinstance(response_data.get("result"), dict) else None,
        response_data.get("output", {}).get(choice_key) if isinstance(response_data.get("output"), dict) else None,
        response_data.get("data", {}).get(choice_key) if isinstance(response_data.get("data"), dict) else None,
    ]

    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
        if isinstance(candidate, dict):
            for key in ("choice", "selected", "selection", "option", "value", "answer", "label", "decision", "output", "result"):
                val = candidate.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return None


def option_to_score(selected_option: Optional[str]) -> float:
    if not selected_option:
        return 0.0
    cleaned = selected_option.strip().strip("'").strip('"')
    if cleaned in SCORE_CRITERIA:
        return SCORE_CRITERIA[cleaned][0]
    cleaned_lower = cleaned.lower()
    for key, (val, _) in SCORE_CRITERIA.items():
        if key.lower() == cleaned_lower or cleaned_lower.startswith(key.split("_")[0]):
            return val
    return 0.0


def extract_scores(
    raw_response: Any,
    key_to_chunk_id: Dict[str, str],
) -> Tuple[Dict[str, float], Dict[str, Optional[str]]]:
    scores: Dict[str, float] = {}
    selected_labels: Dict[str, Optional[str]] = {}
    for q_key, cid in key_to_chunk_id.items():
        opt = extract_jev_selected_option(raw_response, q_key)
        selected_labels[cid] = opt
        scores[cid] = option_to_score(opt)
    return scores, selected_labels


# ==============================================================================
# 4. PIN DECISION LOGIC (NONE / SINGLE / MULTIPLE)
# ==============================================================================

def select_map_pins(
    chunks: List[Dict[str, Any]],
    scores: Dict[str, float],
    selected_labels: Optional[Dict[str, Optional[str]]] = None,
    min_score: float = MIN_SCORE,
    margin: float = WINNER_MARGIN,
    max_pins: int = MAX_PINS,
) -> Dict[str, Any]:
    scored = []
    for c in chunks:
        cid = c["id"]
        scored.append({
            "chunk": c,
            "score": float(scores.get(cid, 0.0)),
            "label": (selected_labels or {}).get(cid),
        })

    scored.sort(key=lambda x: x["score"], reverse=True)
    passing = [item for item in scored if item["score"] >= min_score]

    if not passing:
        return {
            "mode": "none",
            "reason": f"No chunk scored >= {min_score}.",
            "ranked": scored,
            "selected": [],
        }

    best = passing[0]
    if len(passing) == 1:
        return {
            "mode": "single",
            "reason": f"Only '{best['chunk']['id']}' passed min_score ({best['score']:.1f}).",
            "ranked": scored,
            "selected": [best],
        }

    second = passing[1]
    gap = best["score"] - second["score"]
    if gap >= margin:
        return {
            "mode": "single",
            "reason": (
                f"Clear winner '{best['chunk']['id']}' ({best['score']:.1f}) "
                f"leads '{second['chunk']['id']}' ({second['score']:.1f}) by {gap:.1f} >= {margin}."
            ),
            "ranked": scored,
            "selected": [best],
        }

    multi = [
        item for item in passing
        if (best["score"] - item["score"]) < margin
    ][:max_pins]

    return {
        "mode": "multiple",
        "reason": f"Top {len(multi)} chunks are within {margin} points of {best['score']:.1f}.",
        "ranked": scored,
        "selected": multi,
    }


# ==============================================================================
# 5. CLI RUNNER
# ==============================================================================

def read_multiline_input(prompt_label: str) -> str:
    print(f"{prompt_label} (end with a single line containing END):")
    lines = []
    while True:
        line = input()
        if line.strip() == "END":
            break
        lines.append(line)
    return "\n".join(lines).strip()


def main() -> None:
    use_mock = "--mock" in sys.argv
    interactive = "--interactive" in sys.argv

    load_env_files()
    jev_cfg = load_jev_config()

    response_text = ASSISTANT_RESPONSE
    chunks = CHUNKS

    if interactive:
        response_text = read_multiline_input("Paste assistant response")
        raw_chunks_json = read_multiline_input("Paste chunks JSON array")
        chunks = json.loads(raw_chunks_json)

    print("============================================================")
    print("ASSISTANT RESPONSE:")
    print(response_text.strip())
    print("============================================================\n")

    selected_labels: Dict[str, Optional[str]] = {}

    if use_mock:
        print("[MOCK MODE] Using MOCK_SCORES instead of calling jev API.\n")
        scores = MOCK_SCORES
    else:
        api_key = (os.environ.get("JEV_API_KEY") or "").strip()
        if not api_key:
            print(
                "[ERROR] JEV_API_KEY is missing in environment / .env.\n"
                "        Set JEV_API_KEY or pass --mock to test threshold logic locally."
            )
            sys.exit(1)

        state_str = build_pin_state(response_text, chunks)
        jev_schema, key_to_chunk_id = build_jev_scoring_schema(chunks)

        print("[REQUEST] Sending to:", jev_cfg["api_url"])
        raw_resp, elapsed_ms = call_jev_decision(state_str, jev_schema, api_key, jev_cfg)
        print(f"[RAW JEV RESPONSE] ({elapsed_ms:.0f} ms)")
        print(json.dumps(raw_resp, indent=2, ensure_ascii=False))
        print()

        scores, selected_labels = extract_scores(raw_resp, key_to_chunk_id)

    decision = select_map_pins(chunks, scores, selected_labels=selected_labels)

    print("RANKED CHUNKS:")
    for item in decision["ranked"]:
        c = item["chunk"]
        mark = "*" if item in decision["selected"] else " "
        label_str = f" ({item['label']})" if item.get("label") else ""
        print(f"  {mark} [{item['score']:5.1f}%]{label_str} {c.get('title', '')} [{c['id']}]")

    print("\nDECISION:")
    print(f"  Mode:   {decision['mode'].upper()}")
    print(f"  Reason: {decision['reason']}")
    print("  Pins to emit:")
    for item in decision["selected"]:
        c = item["chunk"]
        print(f"    - {c['id']}: {c.get('title')} ({c.get('lat')}, {c.get('lng')})")


if __name__ == "__main__":
    main()