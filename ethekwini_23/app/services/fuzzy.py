from typing import Iterable, Tuple, Optional, Callable, Any

try:
    from rapidfuzz import fuzz, process 
    _HAS_RAPIDFUZZ = True
except Exception:  
    _HAS_RAPIDFUZZ = False
    import difflib

def ratio(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    a, b = str(a).lower(), str(b).lower()
    if _HAS_RAPIDFUZZ:
        return float(fuzz.ratio(a, b))
    
    return float(difflib.SequenceMatcher(None, a, b).ratio() * 100.0)

def token_set_ratio(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    a, b = str(a).lower(), str(b).lower()
    if _HAS_RAPIDFUZZ:
        return float(fuzz.token_set_ratio(a, b))
    
    return ratio(a, b)

def jaccard_tokens(a: str, b: str) -> float:
    
    if not a or not b:
        return 0.0
    sa = {t for t in str(a).lower().split() if t}
    sb = {t for t in str(b).lower().split() if t}
    if not sa or not sb:
        return 0.0
    inter = len(sa & sb)
    union = len(sa | sb)
    return 100.0 * (inter / union)

def best_match(
    query: str,
    candidates: Iterable[Any],
    key: Callable[[Any], str] = lambda x: str(x),
    scorer: Callable[[str, str], float] = token_set_ratio,
) -> Optional[Tuple[Any, float]]:
    best = None
    best_s = -1.0
    q = (query or "").strip()
    if not q:
        return None
    for item in candidates:
        s = scorer(q, key(item))
        if s > best_s:
            best, best_s = item, s
    if best is None:
        return None
    return best, best_s
