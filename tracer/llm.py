"""Disclosure drafting through an OpenAI-compatible chat endpoint (REQ-15, REQ-16, REQ-17, REQ-20).

Gemini serves this protocol at GEMINI_BASE_URL, and the tester's LLM stub serves the same one,
so a session's llm_base_url can point at either. The model writes text; this module decides
what the draft may contain: citations must be evidence of the incident, uncited elements become
"Not yet determined", and materiality conclusions never reach the draft (REQ-08).
"""
import asyncio
import json
import os
import re

import httpx

GEMINI_BASE_URL = 'https://generativelanguage.googleapis.com/v1beta/openai'
DEFAULT_MODEL = 'gemini-3.5-flash-lite'
ELEMENTS = ['nature', 'scope', 'timing', 'impact']
NOT_DETERMINED = 'Not yet determined'
UNAVAILABLE = 'Drafting unavailable'
LLM_TIMEOUT_SECONDS = 60  # REQ-20 / AC-21: no answer within 60 s means drafting is unavailable.

# A draft describes the incident; deciding whether it is material is the approver's job (REQ-08).
MATERIALITY = re.compile(r'\b(is|was|are|were|be|been|deemed|considered|determined)\s+(not\s+|im)?material\b|'
                         r'\bmateriality\b|\b(we|i)\s+(recommend|conclude|advise)\b', re.I)
# REQ-17: technical detail that could help an attacker if disclosed publicly.
SENSITIVE = [
    ('IP address', re.compile(r'\b(?:\d{1,3}\.){3}\d{1,3}(?:/\d{1,2})?\b')),
    ('CVE', re.compile(r'\bCVE-\d{4}-\d{4,}\b', re.I)),
    ('hostname', re.compile(r'\b[a-z][a-z0-9]*(?:-[a-z0-9]+)+\d*\b(?:\.[a-z0-9-]+)*|\b[a-z0-9-]+\.(?:corp|internal|local|lan)\b', re.I)),
    ('unpatched system', re.compile(r'\b(?:unpatched|not (?:yet )?patched|missing (?:security )?patch(?:es)?|end[- ]of[- ]life)\b[^.;]*', re.I)),
    ('firewall rule', re.compile(r'\b(?:firewall|security group|ACL)\b[^.;]*\b(?:rule|port|allow|open)\b[^.;]*', re.I)),
    ('open port', re.compile(r'\bport\s+\d{2,5}\b', re.I)),
]
# Hyphenated words that are ordinary English, not hostnames.
COMMON_HYPHENATED = re.compile(r'^(?:[a-z]+-)+(?:based|level|party|time|term|scale|wide|related|facing|like|up|in|out|on|off|'
                               r'of|to|by|day|date|mail|service|access|alert|report|class|world|user|end)$', re.I)


class DraftingUnavailable(Exception):
    """The LLM errored, timed out, or answered with something that is not a usable draft."""


def configured_model():
    return os.environ.get('GEMINI_MODEL', DEFAULT_MODEL)


def is_gemini(base_url):
    return base_url.rstrip('/') == GEMINI_BASE_URL


def prompt(incident, form_type):
    evidence = [{'evidence_id': e['evidence_id'], 'source': e['source'], 'observed_at': e['observed_at'],
                 'summary': e['summary'], 'impact_categories': e.get('impact_categories', [])}
                for e in incident['evidence']]
    system = (
        'You draft the cybersecurity incident disclosure for SEC ' + form_type + '. A human disclosure '
        'approver reviews every draft. Write in plain, factual language for investors.\n'
        'Return only a JSON object: {"nature": E, "scope": E, "timing": E, "impact": E} where each E is '
        '{"text": string, "citations": [evidence_id, ...]}.\n'
        'Rules:\n'
        '1. Every statement must be supported by the evidence listed, and citations must list the '
        'evidence_id values it relies on. Never invent facts or evidence IDs.\n'
        f'2. If no evidence supports an element, its text must be exactly "{NOT_DETERMINED}" with no citations.\n'
        '3. Describe the material impact or reasonably likely material impact only from evidence; do not '
        'state, judge, or recommend whether the incident is material.\n'
        '4. Do not include IP addresses, hostnames, CVE identifiers, unpatched systems, ports, or firewall '
        'details; describe them in general terms.\n'
        '5. Nature: what happened. Scope: what systems, data, or operations were affected. Timing: when it '
        'was detected and how it unfolded. Impact: effects on operations, finances, data, or customers.')
    user = json.dumps({'incident': {'title': incident['title'], 'discovery_date': incident['discovery_date'],
                                    'determination_date': incident['determination']['determination_date'],
                                    'form_type': form_type},
                       'evidence': evidence}, indent=1)
    return [{'role': 'system', 'content': system}, {'role': 'user', 'content': user}]


async def complete(base_url, messages, client_factory=None):
    """One chat completion; any failure or a silence past 60 s raises DraftingUnavailable."""
    headers = {}
    if is_gemini(base_url):
        key = os.environ.get('GEMINI_API_KEY')
        if not key:
            raise DraftingUnavailable('GEMINI_API_KEY is not configured')
        headers['Authorization'] = 'Bearer ' + key  # Our key is only ever sent to Google's endpoint.
    body = {'model': configured_model(), 'messages': messages, 'temperature': 0.2,
            'response_format': {'type': 'json_object'}}
    make = client_factory or (lambda: httpx.AsyncClient(timeout=LLM_TIMEOUT_SECONDS + 5, trust_env=False))
    try:
        async with make() as client:
            response = await asyncio.wait_for(
                client.post(base_url.rstrip('/') + '/chat/completions', json=body, headers=headers),
                timeout=LLM_TIMEOUT_SECONDS)
        if response.status_code != 200:
            raise DraftingUnavailable(f'LLM returned HTTP {response.status_code}')
        return response.json()['choices'][0]['message']['content']
    except DraftingUnavailable:
        raise
    except (asyncio.TimeoutError, httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
        raise DraftingUnavailable(type(exc).__name__) from exc


def parse(content):
    text = (content or '').strip()
    fenced = re.fullmatch(r'```(?:json)?\s*(.*?)\s*```', text, re.S)
    try:
        data = json.loads(fenced.group(1) if fenced else text)
    except ValueError as exc:
        raise DraftingUnavailable('LLM answer was not JSON') from exc
    if not isinstance(data, dict):
        raise DraftingUnavailable('LLM answer was not a JSON object')
    return data.get('elements', data) if isinstance(data.get('elements'), dict) else data


def sensitive_flags(text):
    flags, seen = [], set()
    for reason, pattern in SENSITIVE:
        for match in pattern.finditer(text):
            excerpt = match.group(0).strip()
            if reason == 'hostname' and (COMMON_HYPHENATED.match(excerpt) or not re.search(r'\d|\.', excerpt)
                                         or re.fullmatch(r'[A-Z]+-\d+', excerpt)):
                continue  # Hostnames carry a digit or a domain; words and IDs like TICKET-001 do not.
            if reason == 'IP address' and not all(int(p) < 256 for p in excerpt.split('/')[0].split('.')):
                continue
            if excerpt.lower() not in seen:
                seen.add(excerpt.lower())
                flags.append({'excerpt': excerpt, 'reason': reason})
    return flags


def element(raw, valid_ids):
    """Apply REQ-16/REQ-08/REQ-17 to one model-written element."""
    if not isinstance(raw, dict) or not isinstance(raw.get('text'), str):
        return {'text': NOT_DETERMINED, 'citations': [], 'sensitive_flags': []}
    text = raw['text'].strip()
    cited = raw.get('citations') if isinstance(raw.get('citations'), list) else []
    citations = list(dict.fromkeys(c for c in cited if c in valid_ids))
    if not text or text == NOT_DETERMINED or not citations or MATERIALITY.search(text):
        return {'text': NOT_DETERMINED, 'citations': [], 'sensitive_flags': []}
    return {'text': text, 'citations': citations, 'sensitive_flags': sensitive_flags(text)}


async def draft_elements(incident, form_type, base_url, client_factory=None):
    data = parse(await complete(base_url, prompt(incident, form_type), client_factory))
    valid_ids = {e['evidence_id'] for e in incident['evidence']}
    # Impact needs evidence a human tagged with an impact category (REQ-05); without it, no claim.
    impact_ids = {e['evidence_id'] for e in incident['evidence'] if e.get('impact_categories')}
    return {name: element(data.get(name), impact_ids if name == 'impact' else valid_ids) for name in ELEMENTS}
