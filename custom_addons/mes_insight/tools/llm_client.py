import json
import time

import requests

ANTHROPIC_VERSION = '2023-06-01'
TOOL_NAME = 'submit_result'
PROVIDER_URLS = {
    'anthropic': 'https://api.anthropic.com',
    'openai': 'https://api.openai.com/v1',
    'gemini': 'https://generativelanguage.googleapis.com/v1beta/openai',
    'moonshot': 'https://api.moonshot.ai/v1',
    'deepseek': 'https://api.deepseek.com',
    'nvidia': 'https://integrate.api.nvidia.com/v1',
    'custom': '',
}
RETRY_STATUSES = (429, 500, 502, 503, 504, 529)
RETRY_DELAYS = (2, 5, 12)
MAX_RETRY_DELAY = 30
MAX_ROUNDS = 6
TOOL_RESULT_CHARS = 16000
TEXT_CHARS = 1500
PROVIDER_OUTPUT_LIMITS = {'deepseek': 8000}
MAX_CALLS_PER_ROUND = 6
MAX_TOOL_CALLS = 16
REPEATED_CALL = {'note': 'The same call was already made in this question; use its result above.'}
TOO_MANY_CALLS = {'error': 'Too many tool calls; answer with the results you already have.'}
NO_TOOLS = '__none__'
FINAL_NOTE = ("No more tool calls are possible. Answer the question now with the data you already have, and "
              "say what you could not check.")
SCHEMA_HINT = ("Reply with one JSON object only, without any other text, that follows this JSON schema: %s")


class LlmError(Exception):

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def base_url(provider, configured):
    url = (configured or PROVIDER_URLS.get(provider) or '').rstrip('/')
    if not url:
        raise LlmError('No API address is set for this provider')
    return url


def retry_delay(response, attempt):
    header = response.headers.get('Retry-After') if response is not None else None
    try:
        wanted = float(header) if header else 0.0
    except ValueError:
        wanted = 0.0
    return min(max(wanted, RETRY_DELAYS[attempt]), MAX_RETRY_DELAY)


def send(method, url, headers, timeout, body=None, sleep=time.sleep):
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            response = requests.request(method, url, headers=headers, timeout=timeout,
                                        data=json.dumps(body) if body is not None else None)
        except requests.ReadTimeout as error:
            raise LlmError('The AI did not answer within %s s. The model is busy or slow; raise AI Timeout or '
                           'choose a faster model' % timeout) from error
        except (requests.ConnectionError, requests.Timeout) as error:
            if attempt == len(RETRY_DELAYS):
                raise LlmError('Connection failed: %s' % error) from error
            sleep(RETRY_DELAYS[attempt])
            continue
        except requests.RequestException as error:
            raise LlmError('Connection failed: %s' % error) from error
        if response.status_code in RETRY_STATUSES and attempt < len(RETRY_DELAYS):
            sleep(retry_delay(response, attempt))
            continue
        if response.status_code >= 400:
            raise LlmError('HTTP %s: %s' % (response.status_code, response.text[:500]), response.status_code)
        try:
            return response.json()
        except ValueError as error:
            raise LlmError('The response is not JSON') from error


def post_json(url, headers, body, timeout):
    return send('POST', url, headers, timeout, body)


def get_json(url, headers, timeout):
    return send('GET', url, headers, timeout)


def clean_key(api_key):
    key = (api_key or '').strip().strip('"\'').strip()
    if key.lower().startswith('bearer '):
        key = key[len('bearer '):].strip()
    return key


def anthropic_headers(api_key):
    return {'x-api-key': clean_key(api_key), 'anthropic-version': ANTHROPIC_VERSION, 'content-type': 'application/json'}


def openai_headers(api_key):
    return {'Authorization': 'Bearer %s' % clean_key(api_key), 'content-type': 'application/json'}


def list_models(provider, configured_url, api_key, timeout, fetch=get_json):
    url = base_url(provider, configured_url)
    if provider == 'anthropic':
        models, after = [], None
        for _page in range(20):
            data = fetch(url + '/v1/models?limit=100' + ('&after_id=%s' % after if after else ''),
                         anthropic_headers(api_key), timeout)
            models += [(item['id'], item.get('display_name') or item['id']) for item in data.get('data') or []]
            if not data.get('has_more'):
                break
            after = data.get('last_id')
        return models
    data = fetch(url + '/models', openai_headers(api_key), timeout)
    models = []
    for item in data.get('data') or []:
        model_id = item.get('id') or ''
        if provider == 'gemini' and model_id.startswith('models/'):
            model_id = model_id[len('models/'):]
        if model_id:
            models.append((model_id, item.get('display_name') or model_id))
    return models


def anthropic_message(url, api_key, model, system, messages, tools, max_tokens, timeout, transport,
                      tool_choice=None):
    body = {'model': model, 'max_tokens': max_tokens, 'system': system, 'messages': messages}
    if tools:
        body['tools'] = [{'name': tool['name'], 'description': tool['description'],
                          'input_schema': tool['schema']} for tool in tools]
    if tool_choice == NO_TOOLS:
        body['tool_choice'] = {'type': 'none'}
    elif tool_choice:
        body['tool_choice'] = {'type': 'tool', 'name': tool_choice}
    data = transport(url + '/v1/messages', anthropic_headers(api_key), body, timeout)
    usage = data.get('usage') or {}
    return data, usage.get('input_tokens', 0), usage.get('output_tokens', 0)


def openai_message(url, api_key, model, system, messages, tools, max_tokens, timeout, transport,
                   tool_choice=None, json_mode=False):
    body = {'model': model, 'max_tokens': max_tokens,
            'messages': [{'role': 'system', 'content': system}] + messages}
    if tools:
        body['tools'] = [{'type': 'function', 'function': {
            'name': tool['name'], 'description': tool['description'], 'parameters': tool['schema']}}
            for tool in tools]
    if tool_choice == NO_TOOLS:
        body['tool_choice'] = 'none'
    elif tool_choice:
        body['tool_choice'] = {'type': 'function', 'function': {'name': tool_choice}}
    if json_mode:
        body['response_format'] = {'type': 'json_object'}
    data = transport(url + '/chat/completions', openai_headers(api_key), body, timeout)
    usage = data.get('usage') or {}
    choices = data.get('choices') or []
    if not choices:
        raise LlmError('The response has no choices')
    message = dict(choices[0].get('message') or {}, _finish=choices[0].get('finish_reason'))
    return message, usage.get('prompt_tokens', 0), usage.get('completion_tokens', 0)


def parse_arguments(raw):
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw or '{}')
    except ValueError as error:
        raise LlmError('The tool arguments are not valid JSON: %s' % error) from error


def call_structured(provider, configured_url, api_key, model, system, user_text, schema, max_tokens, timeout,
                    transport=post_json):
    url = base_url(provider, configured_url)
    tool = {'name': TOOL_NAME, 'description': 'Return the result in the required structure.', 'schema': schema}
    messages = [{'role': 'user', 'content': user_text}]
    if provider == 'anthropic':
        data, tokens_in, tokens_out = anthropic_message(url, api_key, model, system, messages, [tool], max_tokens,
                                                        timeout, transport, tool_choice=TOOL_NAME)
        for block in data.get('content') or []:
            if block.get('type') == 'tool_use' and block.get('name') == TOOL_NAME:
                return block.get('input') or {}, tokens_in, tokens_out
        raise LlmError('The response has no structured result (stop reason: %s)' % data.get('stop_reason'))
    try:
        message, tokens_in, tokens_out = openai_message(url, api_key, model, system, messages, [tool], max_tokens,
                                                        timeout, transport, tool_choice=TOOL_NAME)
        for call in message.get('tool_calls') or []:
            function = call.get('function') or {}
            if function.get('name') == TOOL_NAME:
                return parse_arguments(function.get('arguments')), tokens_in, tokens_out
    except LlmError as error:
        if error.status not in (400, 422):
            raise
    hinted = system + '\n\n' + SCHEMA_HINT % json.dumps(schema)
    message, tokens_in, tokens_out = openai_message(url, api_key, model, hinted, messages, None, max_tokens,
                                                    timeout, transport, json_mode=True)
    content = (message.get('content') or '').strip()
    if content.startswith('```'):
        content = content.strip('`')
        content = content[content.find('{'):]
    return parse_arguments(content), tokens_in, tokens_out


def shrink(data, limit=TOOL_RESULT_CHARS, text_limit=TEXT_CHARS):
    def cut_texts(value):
        if isinstance(value, str):
            return value if len(value) <= text_limit else value[:text_limit] + ' ...'
        if isinstance(value, dict):
            return {key: cut_texts(item) for key, item in value.items()}
        if isinstance(value, list):
            return [cut_texts(item) for item in value]
        return value

    def lists(value, found):
        if isinstance(value, dict):
            for item in value.values():
                lists(item, found)
        elif isinstance(value, list):
            found.append(value)
            for item in value:
                lists(item, found)
        return found

    result = cut_texts(data)
    truncated = False
    while len(json.dumps(result, ensure_ascii=False, default=str)) > limit:
        candidates = [items for items in lists(result, []) if len(items) > 1]
        if not candidates:
            break
        longest = max(candidates, key=lambda items: len(json.dumps(items, ensure_ascii=False, default=str)))
        del longest[max(1, len(longest) // 2):]
        truncated = True
    if truncated and isinstance(result, dict):
        result['truncated'] = 'lists were shortened to fit; ask with a narrower machine, text or period for more'
    return result


def run_tools(provider, configured_url, api_key, model, system, history, tools, execute, max_tokens, timeout,
              max_rounds=MAX_ROUNDS, transport=post_json, token_budget=None):
    url = base_url(provider, configured_url)
    messages = list(history)
    trace, total_in, total_out = [], 0, 0
    seen = set()

    def run_call(name, arguments, position):
        key = '%s %s' % (name, json.dumps(arguments, sort_keys=True, default=str))
        if key in seen:
            return REPEATED_CALL
        if position >= MAX_CALLS_PER_ROUND or len(trace) >= MAX_TOOL_CALLS:
            return TOO_MANY_CALLS
        seen.add(key)
        return shrink(execute(name, arguments))

    for _round in range(max_rounds):
        final = _round == max_rounds - 1 or (token_budget and total_in >= token_budget) \
            or len(trace) >= MAX_TOOL_CALLS
        choice = NO_TOOLS if final else None
        if provider == 'anthropic':
            if final and messages and messages[-1]['role'] == 'user' and isinstance(messages[-1]['content'], list):
                messages[-1] = dict(messages[-1], content=messages[-1]['content'] + [
                    {'type': 'text', 'text': FINAL_NOTE}])
            data, tokens_in, tokens_out = anthropic_message(url, api_key, model, system, messages, tools,
                                                            max_tokens, timeout, transport, tool_choice=choice)
            total_in, total_out = total_in + tokens_in, total_out + tokens_out
            blocks = data.get('content') or []
            calls = [block for block in blocks if block.get('type') == 'tool_use']
            text = '\n'.join(block.get('text', '') for block in blocks if block.get('type') == 'text').strip()
            if not calls or final:
                if text:
                    return text, trace, total_in, total_out, data.get('stop_reason') == 'max_tokens'
                break
            messages.append({'role': 'assistant', 'content': blocks})
            results = []
            for position, call in enumerate(calls):
                output = run_call(call.get('name'), call.get('input') or {}, position)
                trace.append({'tool': call.get('name'), 'arguments': call.get('input') or {}, 'result': output})
                results.append({'type': 'tool_result', 'tool_use_id': call.get('id'),
                                'content': json.dumps(output, ensure_ascii=False, default=str)})
            messages.append({'role': 'user', 'content': results})
            continue
        if final:
            messages.append({'role': 'user', 'content': FINAL_NOTE})
        message, tokens_in, tokens_out = openai_message(url, api_key, model, system, messages, tools,
                                                        max_tokens, timeout, transport, tool_choice=choice)
        total_in, total_out = total_in + tokens_in, total_out + tokens_out
        calls = message.get('tool_calls') or []
        text = (message.get('content') or '').strip()
        if not calls or final:
            if text:
                return text, trace, total_in, total_out, message.get('_finish') == 'length'
            break
        messages.append({'role': 'assistant', 'content': message.get('content') or '', 'tool_calls': calls})
        for position, call in enumerate(calls):
            function = call.get('function') or {}
            try:
                arguments = parse_arguments(function.get('arguments'))
            except LlmError as error:
                arguments, output = {}, {'error': str(error)}
            else:
                output = run_call(function.get('name'), arguments, position)
            trace.append({'tool': function.get('name'), 'arguments': arguments, 'result': output})
            messages.append({'role': 'tool', 'tool_call_id': call.get('id'),
                             'content': json.dumps(output, ensure_ascii=False, default=str)})
    raise LlmError('The model gave no answer after %s rounds' % max_rounds)


def output_limit(provider, wanted):
    return min(wanted, PROVIDER_OUTPUT_LIMITS.get(provider, wanted))
