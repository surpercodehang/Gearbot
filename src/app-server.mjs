import { spawn } from 'node:child_process';
import { createInterface } from 'node:readline';

const runtimeArgs = ['app-server', '--stdio', '-c', 'forced_login_method="chatgpt"',
  '-c', 'model_provider="openai"', '-c', 'web_search="disabled"',
  '--disable', 'shell_tool', '--disable', 'unified_exec', '--disable', 'apps', '--disable', 'plugins'];

// Each operation owns its stdio process. Stopping a GearBot task cannot interrupt the desktop client.
async function withServer(signal, operation) {
  signal.throwIfAborted();
  const env = { ...process.env };
  for (const key of ['OPENAI_API_KEY', 'CODEX_API_KEY', 'GEARBOT_API_KEY', 'OPENAI_BASE_URL',
    'CODEX_SESSION_ID', 'CODEX_THREAD_ID', 'CODEX_TOOL_CALL_ID', 'CODEX_APP_TOOLS_PIPE_PATH']) delete env[key];
  const executable = env.GEARBOT_CODEX_EXE || env.CODEX_APP_RUNTIME_CLI_PATH || 'codex.exe';
  const child = spawn(executable, runtimeArgs, { env, windowsHide: true, stdio: ['pipe','pipe','ignore'] });
  const lines = createInterface({ input: child.stdout });
  const pending = new Map();
  const closed = Promise.withResolvers();
  closed.promise.catch(() => {});
  let serial = 0, failure;

  function fail(error) {
    if (failure) return;
    failure = error;
    for (const request of pending.values()) request.reject(error);
    pending.clear();
    closed.reject(error);
  }
  function send(packet) {
    if (!failure) child.stdin.write(JSON.stringify(packet) + '\n');
  }
  const client = {
    async request(method, params) {
      if (failure) throw failure;
      const id = ++serial;
      const request = Promise.withResolvers();
      pending.set(id, request);
      const timer = setTimeout(() => request.reject(new Error('本机模型服务请求超时：' + method)), 45000);
      try {
        send({id, method, params});
        return await request.promise;
      } finally {
        clearTimeout(timer);
        pending.delete(id);
      }
    },
  };
  async function receive(line) {
    const msg = JSON.parse(line);
    if (msg.method && msg.id !== undefined) {
      if (!client.onRequest || msg.method !== 'item/tool/call') {
        send({id: msg.id, error: {code: -32601, message: 'Unsupported GearBot request'}});
        return;
      }
      const result = await client.onRequest(msg.params);
      send({id: msg.id, result});
    } else if (msg.method) {
      client.onEvent?.(msg.method, msg.params);
    } else {
      const request = pending.get(msg.id);
      if (msg.error) request?.reject(new Error(msg.error.message));
      else request?.resolve(msg.result);
    }
  }
  lines.on('line', line => { receive(line).catch(fail); });
  child.once('error', error => fail(new Error(error.code === 'ENOENT' ? 'missing' : error.message)));
  child.stdin.on('error', fail);
  child.once('close', () => fail(new Error('本机模型服务连接已关闭。')));
  const abort = () => fail(signal.reason);
  signal.addEventListener('abort', abort, {once:true});
  try {
    await client.request('initialize', {clientInfo:{name:'gearbot_workbench', title:'GearBot', version:'1.0'},
      capabilities:{experimentalApi:true}});
    send({method:'initialized'});
    const {account} = await client.request('account/read', {refreshToken:false});
    if (account?.type !== 'chatgpt') throw new Error('login');
    return await Promise.race([operation(client), closed.promise]);
  } finally {
    fail(new Error('本机模型服务连接已关闭。'));
    signal.removeEventListener('abort', abort);
    lines.close();
    child.stdin.end();
    child.kill();
  }
}

export async function checkConnection(model) {
  return withServer(AbortSignal.timeout(45000), async client => {
    let cursor;
    do {
      const page = await client.request('model/list', {includeHidden:true, cursor});
      const selected = page.data.find(entry => entry.model === model || entry.id === model);
      if (selected) return selected;
      cursor = page.nextCursor;
    } while (cursor);
    throw new Error('config');
  });
}

const textInput = text => [{type:'text', text, text_elements:[]}];
const turnInput = (text, images = []) => [...textInput(text),
  ...images.map(path => ({type:'localImage', path}))];

export async function runAgent({model, cwd, instructions, input, tools, execute, signal, onReady, onText,
  onStart, outputSchema, effort}) {
  return withServer(signal, async client => {
    const started = await client.request('thread/start', {cwd, model, modelProvider:'openai',
      ephemeral:true, sandbox:'read-only', approvalPolicy:'never', developerInstructions:instructions,
      dynamicTools:tools.map(tool => ({...tool, type:'function', deferLoading:false}))});
    const threadId = started.thread.id;
    const finished = Promise.withResolvers();
    const fragments = new Map(), seen = new Set();
    const available = new Set(tools.map(tool => tool.name));
    let completeText = false, turnId;
    // Run local engineering actions in order, including when the model sends parallel tool requests.
    let toolQueue = Promise.resolve();
    client.onRequest = params => {
      const action = toolQueue.then(async () => {
        signal.throwIfAborted();
        try {
          if (params.threadId !== threadId || (turnId && params.turnId !== turnId) ||
              !params.callId || seen.has(params.callId) || !available.has(params.tool)) throw new Error('无效或重复的工程工具调用。');
          seen.add(params.callId);
          const result = await execute(params.tool, params.arguments, params.callId);
          const contentItems = [{type:'inputText', text:result.text}];
          if (result.image) contentItems.push({type:'inputImage', imageUrl:result.image});
          return {success:result.success ?? true, contentItems};
        } catch (error) {
          return {success:false, contentItems:[{type:'inputText', text:error.message}]};
        }
      });
      toolQueue = action.catch(() => {});
      return action;
    };
    client.onEvent = (method, p) => {
      if (p?.threadId !== threadId) return;
      if (method === 'item/agentMessage/delta') {
        const text = (fragments.get(p.itemId) || '') + p.delta;
        fragments.set(p.itemId, text);
        onText(p.itemId, text, false);
      } else if (method === 'item/completed' && p.item.type === 'agentMessage') {
        fragments.delete(p.item.id);
        onText(p.item.id, p.item.text, true);
        if (p.item.phase !== 'commentary' && p.item.text.trim()) completeText = true;
      } else if (method === 'turn/completed') {
        finished.resolve(p.turn);
      }
    };
    const history = input.slice(0,-1);
    if (history.length) await client.request('thread/inject_items', {threadId, items:history.map(({role,content}) => ({
      type:'message', role, content:[{type:role === 'assistant' ? 'output_text' : 'input_text', text:content}],
    }))});
    const current = input.at(-1);
    const {turn} = await client.request('turn/start', {
      threadId, input:turnInput(current.content, current.images), outputSchema, effort,
    });
    turnId = turn.id;
    onStart?.({model:started.model, provider:started.modelProvider,
      reasoningEffort:effort ?? started.reasoningEffort, transport:'codex-app-server', auth:'chatgpt'});
    onReady((text, images) => client.request('turn/steer', {
      threadId, expectedTurnId:turnId, input:turnInput(text, images),
    }));
    const result = await finished.promise;
    if (result.status !== 'completed') throw new Error(result.error?.message || '本轮模型任务未完成。');
    if (!completeText) throw new Error('本轮未收到完整回复。');
  });
}
