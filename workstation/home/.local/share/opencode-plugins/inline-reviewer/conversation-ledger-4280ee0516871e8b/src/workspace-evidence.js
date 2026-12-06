// Read-only start/end checkpoint comparison. This detects observable changes;
// it is not a filesystem lock or an atomic snapshot, and excludes ignored files.
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { createHash } from 'node:crypto';
import { createReadStream } from 'node:fs';
import fs from 'node:fs/promises';
import path from 'node:path';
const exec = promisify(execFile);
const digest = text => createHash('sha256').update(text).digest('hex');
export async function captureWorkspaceEvidence(directory) {
  const startedAt = new Date().toISOString();
  try {
    let root = directory;
    const git = async args => (await exec('git', ['-C', root, ...args], {
      encoding:'buffer', timeout:5000, maxBuffer:16*1024*1024, env: { ...process.env, GIT_OPTIONAL_LOCKS: '0' },
    })).stdout;
    root = (await git(['rev-parse', '--show-toplevel'])).toString('utf8').trim();
    const [head, staged, unstaged, names, flags, indexEntries] = await Promise.all([
      git(['rev-parse','HEAD']), git(['diff','--cached','--binary','--no-ext-diff','--no-textconv']),
      git(['diff','--binary','--no-ext-diff','--no-textconv']), git(['ls-files','--others','--exclude-standard','-z']),
      git(['ls-files','-v','-z']), git(['ls-files','--stage','-z']),
    ]);
    if (flags.toString('utf8').split('\0').some(entry => /^[a-zS] /.test(entry))) throw Error('tracked files use assume-unchanged or skip-worktree; git diff cannot verify their contents');
    if (indexEntries.toString('utf8').split('\0').some(entry => entry.startsWith('160000 '))) throw Error('submodule contents are outside this checkpoint coverage');
    const files=names.toString('utf8').split('\0').filter(Boolean).sort();
    if(files.length>512)throw Error('untracked file count exceeds checkpoint budget');
    let total=0;const untracked=[];
    for(const name of files){
      const file=path.join(root,name);const stat=await fs.lstat(file);
      if(stat.isSymbolicLink()){untracked.push([name,'symlink',await fs.readlink(file)]);continue;}
      if(!stat.isFile())throw Error('unsupported untracked file type');
      const hash=createHash('sha256');
      for await(const chunk of createReadStream(file)){
        total+=chunk.length;if(total>64*1024*1024)throw Error('untracked byte count exceeds checkpoint budget');
        hash.update(chunk);
      }
      untracked.push([name,stat.mode&0o777,hash.digest('hex')]);
    }
    const parts={head:head.toString('utf8').trim(),staged:digest(staged),unstaged:digest(unstaged),untracked};
    return {available:true,fingerprint:digest(JSON.stringify(parts)),head:parts.head,startedAt,
      completedAt:new Date().toISOString(),scope:'git HEAD, index/worktree diff and nonignored untracked files; endpoint comparison, not atomic snapshot'};
  } catch(error){
    return {available:false,startedAt,reason: error?.code ? String(error.code) : String(error?.message??'checkpoint unavailable')};
  }
}
