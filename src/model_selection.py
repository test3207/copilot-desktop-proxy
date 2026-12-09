"""Resolve stable, user-selectable aliases against the live desktop model catalog."""
import json
import re

ALIASES = {'copilot-auto': 'opus', 'copilot-opus': 'opus',
           'copilot-sonnet': 'sonnet', 'copilot-haiku': 'haiku'}

# Client configuration policy, not a claim about upstream capacity.
# All models default to 1M. Add exact model IDs here only to opt them out;
# dotted and hyphenated versions are treated as the same model.
CONTEXT_1M_DENYLIST = frozenset()
LITELLM_OUTPUT_RESERVE = 16_000
LITELLM_OPUS_OUTPUT_TOKENS = 32_000
VERIFIED_VISION_MODELS = frozenset({'claude-opus-5-5', 'claude-sonnet-5-5'})


def use_1m_context(model):
    return client_model_id(model) not in {client_model_id(value) for value in CONTEXT_1M_DENYLIST}


def default_client_model_id(model):
    return client_model_id(model) + ('[1m]' if use_1m_context(model) else '')


def default_auto_model(catalog):
    try:
        latest = resolve_model('copilot-auto', catalog)
    except ValueError:
        return 'copilot-auto[1m]'
    return 'copilot-auto[1m]' if use_1m_context(latest) else 'copilot-auto'


def client_model_id(model):
    """Return the bare, hyphenated ID used for capability lookup and matching."""
    model = re.sub(r'\[1m\]$', '', model, flags=re.IGNORECASE)
    if re.fullmatch(r'claude-(?:opus|sonnet|haiku)-\d+(?:\.\d+)+', model):
        return model.replace('.', '-')
    return model


def resolve_model(model, catalog):
    # [1m] is a Claude Code context hint, never part of a provider's model ID.
    model = re.sub(r'\[1m\]$', '', model, flags=re.IGNORECASE)
    family = ALIASES.get(model)
    if not family:
        if any(entry['model_id'] == model for entry in catalog):
            return model
        for entry in catalog:
            if client_model_id(entry['model_id']) == model:
                return entry['model_id']
        return model
    candidates = []
    for entry in catalog:
        name = entry['model_id']
        match = re.fullmatch(r'claude-' + family + r'-(\d+(?:[.-]\d+)*)(?:-latest)?', name)
        if match:
            version = tuple(int(n) for n in re.split(r'[.-]', match[1]) if len(n) < 6)
            candidates.append((version, name))
    if not candidates:
        raise ValueError('The desktop catalog has no supported ' + family + ' model.')
    return max(candidates)[1]


def public_model_rows(catalog):
    rows = []
    for entry in catalog:
        name = entry['model_id']
        rows.append({'id': default_client_model_id(name), 'object': 'model', 'type': 'model',
                     'display_name': name.replace('claude-', 'Claude ').replace('opus-', 'Opus ').replace('sonnet-', 'Sonnet ').replace('haiku-', 'Haiku '),
                     'description': 'Copilot desktop · fixed version' + (' · 1M CLI window' if use_1m_context(name) else ''),
                     'upstream_model': name, 'created': 0, 'owned_by': 'microsoft-copilot'})
    for alias in ALIASES:
        try:
            resolved = resolve_model(alias, catalog)
        except ValueError:
            continue  # No model from this family in the current catalog.
        large = use_1m_context(resolved)
        row = {'id': alias + ('[1m]' if large else ''), 'object': 'model', 'type': 'model',
               'display_name': alias.replace('copilot-', 'Copilot ').title() +
                               (' (1M CLI window)' if large else ' (standard CLI window)'),
               'resolved_model': resolved, 'created': 0, 'owned_by': 'microsoft-copilot'}
        rows.append(row)
        if alias == 'copilot-auto' and large:
            rows.append({**row, 'id': alias, 'display_name': 'Copilot Auto (200K CLI window)'})
    return rows


def litellm_catalog(catalog, *, groups):
    capabilities = {}
    for entry in catalog:
        raw = entry.get('supported_reasoning_efforts') or '[]'
        levels = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(levels, list) or not all(isinstance(level, str) and level for level in levels):
            raise ValueError('Invalid reasoning effort list in model catalog.')
        model = entry['model_id']
        info = {'supports_reasoning': bool(levels), 'reasoning_effort_levels': levels}
        if client_model_id(model) in ('claude-opus-5', 'claude-opus-5-5'):
            info['max_output_tokens'] = LITELLM_OPUS_OUTPUT_TOKENS
        if 'supports_vision' in entry:
            info['supports_vision'] = entry['supports_vision'] is True
        elif client_model_id(model) in VERIFIED_VISION_MODELS:
            info['supports_vision'] = True
        capabilities[model] = info

    rows = []
    for row in public_model_rows(catalog):
        name = row['id']
        upstream = row.get('upstream_model') or row['resolved_model']
        info = capabilities[upstream]
        if groups:
            rows.append({'model_group': name, 'supported_reasoning_efforts': info['reasoning_effort_levels']})
        else:
            # VS Code displays input + output; keep their sum equal to the advertised window.
            window = 1_000_000 if name.endswith('[1m]') else 200_000
            output = info.get('max_output_tokens', LITELLM_OUTPUT_RESERVE)
            rows.append({'model_name': name, 'model_info': {
                'mode': 'chat', 'context_length': window, 'max_input_tokens': window - output,
                'supports_prompt_caching': client_model_id(upstream) == 'claude-opus-5-5', **info}})
    return {'data': rows}


def replace_model(raw, model):
    """Replace only a top-level model string; all other JSON bytes stay identical."""
    text = raw.decode('utf-8')
    decoder = json.JSONDecoder()
    index = text.index('{') + 1
    while True:
        while text[index].isspace() or text[index] == ',': index += 1
        if text[index] == '}': break
        key, end = decoder.raw_decode(text, index)
        index = end
        while text[index].isspace(): index += 1
        if text[index] != ':': raise ValueError('Invalid JSON field.')
        index += 1
        while text[index].isspace(): index += 1
        _, end = decoder.raw_decode(text, index)
        if key == 'model':
            return (text[:index] + json.dumps(model) + text[end:]).encode('utf-8')
        index = end
    raise ValueError('A model field is required.')
