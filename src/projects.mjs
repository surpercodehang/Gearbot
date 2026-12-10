import { randomUUID } from 'node:crypto';
import { constants, createWriteStream, lstatSync, unlinkSync } from 'node:fs';
import { copyFile } from 'node:fs/promises';
import { projectFile } from './deliverables.mjs';
import { fileSha256 } from './masta-review.mjs';
import { link, mkdir, readdir, realpath, rm } from 'node:fs/promises';
import { dirname, extname, join, resolve } from 'node:path';
import { Transform } from 'node:stream';
import { pipeline } from 'node:stream/promises';
import { DatabaseSync } from 'node:sqlite';
import { projectTypes } from './skill-routing.mjs';

const projectQuery="SELECT p.id, p.name, COALESCE(t.type,'auto') AS type FROM projects p LEFT JOIN project_types t ON t.project_id=p.id";

export class Projects {
  constructor(root) {
    this.root = root;
    this.db = new DatabaseSync(join(root, 'gearbot.sqlite'));
    this.db.exec([
      'PRAGMA busy_timeout = 5000;',
      'CREATE TABLE IF NOT EXISTS revision_jobs (chat_id TEXT NOT NULL, request_id TEXT NOT NULL, owner TEXT NOT NULL, expires INTEGER NOT NULL, PRIMARY KEY(chat_id,request_id));',
      'CREATE TABLE IF NOT EXISTS model_revisions (chat_id TEXT NOT NULL, request_id TEXT NOT NULL, digest TEXT NOT NULL, response TEXT NOT NULL, PRIMARY KEY(chat_id,request_id));',
      'PRAGMA journal_mode = WAL;',
      'PRAGMA foreign_keys = ON;',
      'CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, created INTEGER NOT NULL);',
      'CREATE TABLE IF NOT EXISTS project_types (project_id TEXT PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE, type TEXT NOT NULL);',
      "CREATE TABLE IF NOT EXISTS chats (id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), title TEXT NOT NULL DEFAULT '新对话', thread_id TEXT, updated INTEGER NOT NULL);",
      'CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY, chat_id TEXT NOT NULL REFERENCES chats(id), role TEXT NOT NULL, text TEXT NOT NULL);',
      'CREATE INDEX IF NOT EXISTS project_chats ON chats(project_id, updated DESC);',
      'CREATE INDEX IF NOT EXISTS chat_messages ON messages(chat_id, id);',
      'CREATE TABLE IF NOT EXISTS masta_releases (project_id TEXT NOT NULL REFERENCES projects(id), path TEXT NOT NULL, model_hash TEXT NOT NULL, source_path TEXT NOT NULL, source_hash TEXT NOT NULL, PRIMARY KEY (project_id, path));',
    ].join('\n'));
    this.db.exec('BEGIN IMMEDIATE');
    try {
      const columns = this.db.prepare('PRAGMA table_info(messages)').all();
      if (!columns.some(column => column.name === 'attachments')) {
        this.db.exec("ALTER TABLE messages ADD COLUMN attachments TEXT NOT NULL DEFAULT '[]'");
      }
      for (const [name,type] of [['created_at','INTEGER'],['ended_at','INTEGER'],['turn_state','TEXT'],['skill_route','TEXT']]) {
        if (!columns.some(column => column.name === name)) this.db.exec('ALTER TABLE messages ADD COLUMN '+name+' '+type);
      }
      this.db.exec('CREATE TABLE IF NOT EXISTS frozen_files (project_id TEXT NOT NULL, source TEXT NOT NULL, hash TEXT NOT NULL, path TEXT NOT NULL, PRIMARY KEY(project_id,source,hash))');
      const chatColumns = this.db.prepare('PRAGMA table_info(chats)').all();
      if (!chatColumns.some(column => column.name === 'masta_tool')) {
        this.db.exec('ALTER TABLE chats ADD COLUMN masta_tool INTEGER NOT NULL DEFAULT 0');
      }
      const releaseColumns = this.db.prepare('PRAGMA table_info(masta_releases)').all();
      if (!releaseColumns.some(column => column.name === 'sources')) {
        this.db.exec('ALTER TABLE masta_releases ADD COLUMN sources TEXT');
      }
      this.db.exec('COMMIT');
    } catch (error) {
      this.db.exec('ROLLBACK');
      throw error;
    }
  }

  list() {
    return this.db.prepare(projectQuery+' ORDER BY p.created DESC, p.rowid DESC').all();
  }

  get(id) {
    return this.db.prepare(projectQuery+' WHERE p.id = ?').get(id);
  }

  setType(id,type) {
    if(!projectTypes.includes(type))throw new Error('无效项目类型。');
    this.db.prepare('INSERT INTO project_types (project_id,type) VALUES (?,?) ON CONFLICT(project_id) DO UPDATE SET type=excluded.type').run(id,type);
    return this.get(id);
  }

  async create(name,type='auto') {
    if(!projectTypes.includes(type))throw new Error('无效项目类型。');
    const id = randomUUID();
    const cwd = join(this.root, 'projects', id);
    await mkdir(join(cwd, '资料'), { recursive: true });
    this.db.exec('BEGIN IMMEDIATE');
    try {
      this.db.prepare('INSERT INTO projects (id,name,created) VALUES (?, ?, ?)').run(id, name, Date.now());
      const project=this.setType(id,type);
      this.db.exec('COMMIT');
      return project;
    } catch(error) {
      this.db.exec('ROLLBACK');
      throw error;
    }
  }

  async directory(project) {
    const base = join(this.root, 'projects');
    const cwd = await realpath(join(base, project.id));
    if (dirname(cwd) !== await realpath(base) || cwd !== resolve(base, project.id)) {
      throw new Error('Unexpected project directory');
    }
    return cwd;
  }

  async sourceDirectory(project) {
    const cwd = await this.directory(project);
    const path = join(cwd, '资料');
    await mkdir(path, { recursive: true });
    if (await realpath(path) !== path) throw new Error('Unexpected source directory');
    return path;
  }

  async files(project) {
    const path = await this.sourceDirectory(project);
    const entries = await readdir(path, { withFileTypes: true });
    return entries.filter(entry => entry.isFile()).map(entry => entry.name).sort((a, b) => a.localeCompare(b, 'zh-CN'));
  }

  frozenPath(projectId, source, hash) {
    return this.db.prepare('SELECT path FROM frozen_files WHERE project_id=? AND source=? AND hash=?')
      .get(projectId,source.replaceAll('\\','/').toLowerCase(),hash)?.path;
  }

  jobRunning(projectId, chatId=null) {
    return !!this.db.prepare('SELECT 1 FROM revision_jobs j JOIN chats c ON c.id=j.chat_id WHERE c.project_id=? AND (? IS NULL OR c.id=?) AND j.expires>? LIMIT 1')
      .get(projectId,chatId,chatId,Date.now());
  }

  async removeSource(project,name) {
    if (!(await this.files(project)).includes(name)) return 'missing';
    const cwd=await this.directory(project),source='资料/'+name;
    const file=await projectFile(cwd,source);
    if (!file) return 'missing';
    const initial=lstatSync(file.path,{bigint:true});
    const readReferences=()=>this.db.prepare('SELECT source_path,source_hash,sources FROM masta_releases WHERE project_id=?').all(project.id)
      .flatMap(row=>row.sources?JSON.parse(row.sources):[{path:row.source_path,sha256:row.source_hash}])
      .filter(ref=>ref.path.replaceAll('\\','/').toLowerCase()===source.toLowerCase());
    const references=readReferences();
    let archive,hash;
    if (references.length) {
      hash=await fileSha256(file.path);
      if (references.some(ref=>ref.sha256===hash)) {
        const root=join(cwd,'资料版本'),dir=join(root,hash);
        for (const folder of [root,dir]) {
          await mkdir(folder,{recursive:true});
          if (await realpath(folder)!==folder) throw Error('资料归档目录已变更。');
        }
        archive='资料版本/'+hash+'/'+name;
        const dst=join(dir,name);
        try { await copyFile(file.path,dst,constants.COPYFILE_EXCL); }
        catch (error) { if(error.code!=='EEXIST')throw error; }
        const saved=await projectFile(cwd,archive);
        if (!saved || await fileSha256(saved.path)!==hash) throw Error('版本依据副本校验失败。');
      }
    }
    this.db.exec('BEGIN IMMEDIATE');
    try {
      if (this.jobRunning(project.id)) throw Error('jobRunning');
      if(JSON.stringify(references)!==JSON.stringify(readReferences()))throw Error('建模依据已变更，请重试。');
      const current=lstatSync(file.path,{bigint:true});
      if (current.ino!==initial.ino || current.mtimeNs!==initial.mtimeNs || current.size!==initial.size) throw Error('资料已变更，请刷新后重试。');
      if (archive) this.db.prepare('INSERT OR IGNORE INTO frozen_files VALUES (?,?,?,?)').run(project.id,source.toLowerCase(),hash,archive);
      unlinkSync(file.path);
      this.db.exec('COMMIT');
      return 'deleted';
    } catch (error) { this.db.exec('ROLLBACK'); throw error; }
  }

  deleteChat(projectId,chatId) {
    this.db.exec('BEGIN IMMEDIATE');
    try {
      if (this.jobRunning(projectId,chatId)) throw Error('jobRunning');
      if (!this.chat(projectId,chatId)) throw Error('chatMissing');
      for (const table of ['messages','revision_jobs','model_revisions']) this.db.prepare('DELETE FROM '+table+' WHERE chat_id=?').run(chatId);
      this.db.prepare('DELETE FROM chats WHERE id=? AND project_id=?').run(chatId,projectId);
      if (!this.chats(projectId).length) this.createChat(projectId);
      const chats=this.chats(projectId);
      this.db.exec('COMMIT');
      return chats;
    } catch (error) { this.db.exec('ROLLBACK'); throw error; }
  }

  async upload(project, name, request) {
    if (!name || name.length > 160 || /[\\/:*?"<>|\u0000-\u001f]|[ .]$/.test(name) ||
        /^(con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])(?:\.|$)/i.test(name)) return { state: 'invalid' };
    const limit = 128 * 1024 * 1024;
    if (Number(request.headers['content-length']) > limit) return { state: 'large' };
    const directory = await this.sourceDirectory(project);
    const extension = extname(name);
    const stem = name.slice(0, name.length - extension.length);
    const staging = join(await this.directory(project), '.upload-' + randomUUID());
    let bytes = 0;
    const bound = new Transform({
      transform(chunk, _, callback) {
        bytes += chunk.length;
        if (bytes > limit) callback(Object.assign(new Error('File too large'), { code: 'SIZE_LIMIT' }));
        else callback(null, chunk);
      },
    });
    try {
      await pipeline(request.iterator({ destroyOnReturn: false }), bound, createWriteStream(staging, { flags: 'wx' }));
      for (let number = 1; number <= 1000; number++) {
        const candidate = number === 1 ? name : stem + ' (' + number + ')' + extension;
        try {
          await link(staging, join(directory, candidate));
          return { state: 'done', name: candidate };
        } catch (error) {
          if (error.code !== 'EEXIST') throw error;
        }
      }
      return { state: 'conflict' };
    } catch (error) {
      if (error.code === 'SIZE_LIMIT') return { state: 'large' };
      throw error;
    } finally {
      await rm(staging, { force: true });
    }
  }

  chats(projectId) {
    return this.db.prepare('SELECT id, title FROM chats WHERE project_id = ? ORDER BY updated DESC, rowid DESC').all(projectId);
  }

  chat(projectId, id) {
    return this.db.prepare('SELECT * FROM chats WHERE project_id = ? AND id = ?').get(projectId, id);
  }

  createChat(projectId) {
    const id = randomUUID();
    this.db.prepare('INSERT INTO chats (id, project_id, updated) VALUES (?, ?, ?)').run(id, projectId, Date.now());
    return { id, title: '新对话' };
  }

  messages(chatId) {
    return this.db.prepare('SELECT role, text, attachments, created_at AS startedAt, ended_at AS endedAt, turn_state AS turnState, skill_route AS skillRoute FROM messages WHERE chat_id = ? ORDER BY id')
      .all(chatId).map(message => ({ ...message, attachments: JSON.parse(message.attachments) }));
  }

  setThread(chatId, threadId, toolVersion) {
    this.db.prepare('UPDATE chats SET thread_id = ?, masta_tool = ? WHERE id = ?').run(threadId, toolVersion, chatId);
  }

  releaseMasta(projectId, release, afterSave) {
    const sources = release.inputs ?? [{ path: release.sourcePath, sha256: release.sourceSha256 }];
    const save = this.db.prepare(
      'INSERT INTO masta_releases (project_id, path, model_hash, source_path, source_hash, sources) VALUES (?, ?, ?, ?, ?, ?) ' +
      'ON CONFLICT (project_id, path) DO UPDATE SET model_hash=excluded.model_hash, source_path=excluded.source_path, source_hash=excluded.source_hash, sources=excluded.sources',
    );
    this.db.exec('BEGIN IMMEDIATE');
    try {
      save.run(projectId, release.model.toLowerCase(), release.modelSha256, sources[0]?.path ?? '', sources[0]?.sha256 ?? '', JSON.stringify(sources));
      if (release.resultPath) {
        const resultSources = [...sources, { path: release.model, sha256: release.modelSha256 }];
        save.run(projectId, release.resultPath.toLowerCase(), release.resultsSha256, release.model, release.modelSha256, JSON.stringify(resultSources));
      }
      afterSave?.();
      this.db.exec('COMMIT');
    } catch (error) {
      this.db.exec('ROLLBACK');
      throw error;
    }
  }

  mastaRelease(projectId, path) {
    const release = this.db.prepare('SELECT model_hash, source_path, source_hash, sources FROM masta_releases WHERE project_id = ? AND path = ?')
      .get(projectId, path.toLowerCase());
    if (!release) return;
    return {
      sha256: release.model_hash,
      sources: (release.sources ? JSON.parse(release.sources) : [{ path: release.source_path, sha256: release.source_hash }])
        .map(ref=>({...ref,path:this.frozenPath(projectId,ref.path,ref.sha256)??ref.path})),
    };
  }

  addPrompt(chatId, text, attachments, at=Date.now(), run) {
    this.db.exec('BEGIN IMMEDIATE');
    try {
      const existing = this.db.prepare('SELECT 1 FROM messages WHERE chat_id = ? LIMIT 1').get(chatId);
      const title = Array.from((text || attachments[0]).replace(/\s+/g, ' ')).slice(0, 34).join('');
      this.db.prepare('UPDATE chats SET updated = ?, title = CASE WHEN ? THEN title ELSE ? END WHERE id = ?')
        .run(Date.now(), existing ? 1 : 0, title, chatId);
      const row=this.addEntry(chatId,'user',text,attachments,at);
      if(run){
        this.db.prepare("UPDATE messages SET turn_state='started' WHERE id=?").run(row);
        this.db.prepare('INSERT INTO revision_jobs VALUES (?,?,?,?)').run(chatId,run.id,run.id,run.expires);
      }
      this.db.exec('COMMIT');
      return row;
    } catch (error) {
      this.db.exec('ROLLBACK');
      throw error;
    }
  }

  addNotice(chatId, text,at=Date.now()) {
    return this.addEntry(chatId,'notice',text,[],at);
  }

  addEntry(chatId, role, text, attachments = [], at=Date.now(), end=null) {
    return this.db.prepare('INSERT INTO messages (chat_id, role, text, attachments, created_at, ended_at) VALUES (?, ?, ?, ?, ?, ?)')
      .run(chatId, role, text, JSON.stringify(attachments),at,end).lastInsertRowid;
  }

  updateEntry(id, text, end=null) {
    this.db.prepare('UPDATE messages SET text = ?, ended_at=COALESCE(?,ended_at) WHERE id = ?').run(text,end,id);
  }
}
