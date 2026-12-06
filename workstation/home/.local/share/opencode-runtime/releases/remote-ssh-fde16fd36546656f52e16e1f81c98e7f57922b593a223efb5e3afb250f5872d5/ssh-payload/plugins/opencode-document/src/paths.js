// Central path layout for the opencode-document backend (host side).
// Sandbox-internal paths are built in sandbox.js from these host paths.
import os from 'node:os';
import path from 'node:path';

const HOME = os.homedir();
// Data root (CAS, jobs, logs, locks, tmp). Hermetic tests may redirect it
// with OPENCODE_DOCUMENT_ROOT (set before importing src modules). The
// Candidate install paths are explicit; local defaults retain their installed layout.
export const INSTALL_ROOT = process.env.OPENCODE_DOCUMENT_INSTALL_ROOT ? path.resolve(process.env.OPENCODE_DOCUMENT_INSTALL_ROOT) : path.join(HOME, '.local', 'share', 'opencode-document');
export const MINERU_HOME = path.join(INSTALL_ROOT, 'mineru');
export const VENV = path.join(MINERU_HOME, '4.0.7', 'venv');
export const KIT = path.join(VENV, 'bin', 'mineru-kit');
export const PYTHON = path.join(VENV, 'bin', 'python');
export const CONFIG = path.join(MINERU_HOME, 'config.yaml');
export const MODEL_BASE_DIR = process.env.OPENCODE_DOCUMENT_MODEL_ROOT ? path.resolve(process.env.OPENCODE_DOCUMENT_MODEL_ROOT) : path.join(HOME, 'ai', 'models', 'mineru-4.0.7-onnx');
export const MODEL_MANIFEST = path.join(MINERU_HOME, 'model-bundle.sha256');

export const ROOT = process.env.OPENCODE_DOCUMENT_ROOT
  ? path.resolve(process.env.OPENCODE_DOCUMENT_ROOT)
  : INSTALL_ROOT;
export const INSTALL_STATE = path.join(ROOT, 'install-state.json');

export const CAS = path.join(ROOT, 'cas');
export const CAS_SOURCES = path.join(CAS, 'sources');
export const CAS_PARSES = path.join(CAS, 'parses');
// v2: poppler layer per document (meta + per-page text/signals)
export const CAS_PDF = path.join(CAS, 'pdf');
export const PATH_INDEX = path.join(CAS, 'path-index.json');

export const JOBS = path.join(ROOT, 'jobs');
export const LOGS = path.join(ROOT, 'logs');
export const LOCKS = path.join(ROOT, 'locks');
export const TMP = path.join(ROOT, 'tmp');

// Sandbox-internal (namespaced) paths
export const SBX_WORK = '/work';
export const SBX_HOME = '/work/home';
export const SBX_MINERU_HOME = '/work/home/.mineru';
export const SBX_INPUT = '/work/in/input';
export const SBX_OUT = '/work/out';

export const MINERU_VERSION = '4.0.7';

export function jobPaths(jobId) {
  return {
    dir: path.join(TMP, jobId),
    work: path.join(TMP, jobId, 'work'),
    inDir: path.join(TMP, jobId, 'work', 'in'),
    outDir: path.join(TMP, jobId, 'work', 'out'),
    precheck: path.join(TMP, jobId, 'work', 'precheck'),
    locks: path.join(TMP, jobId, 'locks'),
    jobRecord: path.join(JOBS, `${jobId}.json`),
    logFile: path.join(LOGS, `${jobId}.log`),
  };
}
