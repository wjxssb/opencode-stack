"""Jedi source analysis, isolated by the provider in one fresh process/query.

Private parser cache and complete before/after project byte manifests. No imports
or execution of the indexed project. Runtime dispatch completeness is UNKNOWN.
"""
import ast
import os
from pathlib import Path
import re
import tempfile
import jedi
from jedi.api.environment import InterpreterEnvironment
from .snapshot import snapshot, digest

FRONTEND='jedi-'+jedi.__version__

class PyGraph:
    def __init__(self, root, max_files=4000):
        self.root=Path(root).resolve(strict=True)
        self.max_files=max_files
        self.cache=tempfile.TemporaryDirectory(prefix='jedi-query-',dir=os.environ.get('ENGMEM_CODE_CACHE_ROOT'))
        jedi.settings.cache_directory=self.cache.name
        # Jedi requires its parser cache for inferred-name lookup. It is isolated
        # to this owned process/query; no concurrent Jedi threads share it.
        jedi.settings.fast_parser=True
        self.project=jedi.Project(str(self.root),added_sys_path=[str(self.root)],smart_sys_path=False)
        self.env=InterpreterEnvironment()
        self._texts={};self.manifest=None
        self.refresh()

    def close(self):self.cache.cleanup()

    def refresh(self):
        manifest,texts=snapshot(self.root,self.max_files)
        if manifest!=self.manifest:
            jedi.cache.clear_time_caches(delete_all=True)
            for p in Path(self.cache.name).rglob('*.pkl'):p.unlink()
            self.manifest,self._texts=manifest,texts

    def _script(self, path):
        rel=self._rel(path)
        if rel not in self._texts:raise ValueError('source_outside_snapshot')
        return jedi.Script(code=self._texts[rel].decode('utf-8',errors='replace'),path=str(path),project=self.project,environment=self.env)

    def _rel(self, path):
        try:return str(Path(path).resolve().relative_to(self.root))
        except ValueError:return None

    def declarations(self, name):
        out=[]
        for rel,raw in self._texts.items():
            if not rel.endswith('.py'):continue
            p=self.root/rel
            try:
                lines=raw.decode('utf-8',errors='replace').splitlines()
                for n in self._script(p).get_names(all_scopes=True,definitions=True):
                    if n.type=='function' and n.name==name and re.match(r'\s*(async\s+)?def\s+'+re.escape(name)+r'\b',lines[n.line-1]):out.append(n)
            except (OSError,SyntaxError,ValueError,IndexError):continue
        return out

    @staticmethod
    def _enclosing(name):
        scope=name.parent()
        while scope is not None and scope.type not in ('function','module'):scope=scope.parent()
        return '<module>' if scope is None or scope.type=='module' else scope.name

    @staticmethod
    def _identity(name):return (str(Path(name.module_path).resolve()),name.line,name.column)

    def _node(self,name):
        return {'name':name.name,'file':self._rel(name.module_path),'line':name.line,'column':name.column,
                'qualified_name':name.full_name,'kind':name.type}

    def _references(self, decl):
        return self._script(Path(decl.module_path)).get_references(decl.line,decl.column,scope='project')

    def references(self,decl):
        return [self._node(r) for r in self._references(decl) if r.module_path and self._rel(r.module_path) in self.manifest]+self._alias_calls(decl)

    def _alias_calls(self,decl):
        """Jedi get_references stops at some `from x import f as alias` bindings.
        Resolve those call sites with Jedi goto; spelling alone never makes an edge.
        """
        out=[]
        for rel,raw in self._texts.items():
            if not rel.endswith('.py'):continue
            try:tree=ast.parse(raw)
            except SyntaxError:continue
            aliases={n.asname for node in ast.walk(tree) if isinstance(node,ast.ImportFrom)
                     for n in node.names if n.name==decl.name and n.asname}
            if not aliases:continue
            parents={id(child):parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
            script=self._script(self.root/rel)
            for node in ast.walk(tree):
                if not isinstance(node,ast.Call) or not isinstance(node.func,ast.Name) or node.func.id not in aliases:continue
                func=node.func
                line=raw.decode('utf-8',errors='replace').splitlines()[func.lineno-1]
                column=len(line.encode()[:func.col_offset].decode('utf-8',errors='replace'))
                targets=script.goto(func.lineno,column,follow_imports=True)
                if len(targets)!=1 or self._identity(targets[0])!=self._identity(decl):continue
                owner=parents.get(id(node))
                while owner is not None and not isinstance(owner,(ast.FunctionDef,ast.AsyncFunctionDef)):
                    owner=parents.get(id(owner))
                out.append({'name':func.id,'file':rel,'line':func.lineno,'column':column,
                            'caller':owner.name if owner is not None else '<module>','kind':'reference'})
        return out

    def callers(self,decl):
        out={(r['caller'],r['file'],r['line']) for r in self._alias_calls(decl)}
        for ref in self._references(decl):
            if ref.is_definition() or not ref.module_path:continue
            rel=self._rel(ref.module_path)
            if rel not in self._texts:continue
            try:line=self._texts[rel].decode('utf-8',errors='replace').splitlines()[ref.line-1]
            except IndexError:continue
            after=line[ref.column+len(ref.name):].lstrip()
            if after.startswith('('):out.add((self._enclosing(ref),rel,ref.line))
        return out

    def _callee_nodes(self,decl):
        script=self._script(Path(decl.module_path));tree=script._module_node
        node=tree.get_leaf_for_position((decl.line,decl.column))
        while node is not None and node.type!='funcdef':node=node.parent
        if node is None:return [],[{'kind':'definition_not_resolved'}]
        out={};unknown=[];stack=[node]
        while stack:
            n=stack.pop()
            if n is not node and n.type in ('funcdef','classdef'):continue
            if n.type in ('power','atom_expr'):
                children=n.children
                for i,c in enumerate(children):
                    if c.type!='trailer' or c.children[0]!='(':continue
                    prev=children[i-1]
                    leaf=prev.children[1] if prev.type=='trailer' and prev.children[0]=='.' else prev
                    if getattr(leaf,'type',None)!='name':
                        unknown.append({'kind':'dynamic_call','line':n.start_pos[0]});continue
                    defs=script.goto(*leaf.start_pos,follow_imports=True)
                    hits=[d for d in defs if d.module_path and self._rel(d.module_path) in self.manifest and d.type=='function']
                    if len(defs)==1 and len(hits)==1:out[self._identity(hits[0])]=hits[0]
                    else:unknown.append({'kind':'dynamic_ambiguous_or_external_call','name':leaf.value,'line':leaf.start_pos[0]})
            stack.extend(getattr(n,'children',[]))
        return list(out.values()),unknown

    def callees(self,decl):
        nodes,unknown=self._callee_nodes(decl)
        return {n.name for n in nodes},len(unknown)

    def _caller_definition(self,name,rel,call_line):
        # A name+file is not a function identity: separate classes may define
        # identical method names. The actual call site's enclosing AST selects
        # the exact Jedi declaration; no project-name expansion is allowed.
        try:
            tree=ast.parse(self._texts[rel])
        except (SyntaxError,KeyError):return None
        scopes=[n for n in ast.walk(tree) if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))
                and n.name==name and n.lineno<=call_line<=n.end_lineno]
        if not scopes:return None
        scope=min(scopes,key=lambda n:n.end_lineno-n.lineno)
        hits=[d for d in self.declarations(name) if self._rel(d.module_path)==rel and d.line==scope.lineno]
        return hits[0] if len(hits)==1 else None

    def impact_nodes(self,decl,depth=2):
        seen={};frontier=[decl]
        for _ in range(depth):
            nxt=[]
            for d in frontier:
                for caller,rel,call_line in self.callers(d):
                    parent=self._caller_definition(caller,rel,call_line) if caller!='<module>' else None
                    if parent is None:
                        key=(rel,caller,call_line)
                        seen[key]={'name':caller,'file':rel,'line':call_line,'expansion':'UNKNOWN'}
                        continue
                    key=self._identity(parent)
                    if key in seen:continue
                    seen[key]=self._node(parent)
                    nxt.append(parent)
            frontier=nxt
        return list(seen.values())

    def impact(self,decl,depth=2):
        # Compatibility projection for the preserved historical benchmark.
        return {(n['name'],n['file']) for n in self.impact_nodes(decl,depth)}

    def path(self,start,finish,depth=6):
        goal=self._identity(finish);seen={self._identity(start)};frontier=[(start,[])]
        if self._identity(start)==goal:return [self._node(start)]
        for _ in range(depth):
            nxt=[]
            for decl,chain in frontier:
                for target in self._callee_nodes(decl)[0]:
                    identity=self._identity(target)
                    if identity in seen:continue
                    route=chain+[self._node(target)]
                    if identity==goal:return route
                    seen.add(identity);nxt.append((target,route))
            frontier=nxt
        return None

    def file_hashes(self,paths):
        return {self._rel(p):self.manifest[self._rel(p)] for p in set(paths) if self._rel(p) in self.manifest}

    def context(self,name,to=None,depth=2,limit=2):
        self.refresh();decls=self.declarations(name);results=[]
        for d in decls[:limit]:
            callees,unknown=self._callee_nodes(d)
            row={'name':d.name,'kind':d.type,'definition':self._node(d),
                 'callers':[{'name':n,'file':f,'line':l} for n,f,l in sorted(self.callers(d))],
                 'callees':[self._node(n) for n in callees], 'references':self.references(d),
                 'impact':sorted(self.impact_nodes(d,depth),key=lambda n:(n['file'],n['line'],n['name'])), 'unknowns':unknown}
            if to:
                targets=self.declarations(to)
                row['path']=self.path(d,targets[0]) if len(targets)==1 else None
                row['path_status']='resolved' if row['path'] is not None else 'UNKNOWN'
            results.append(row)
        after,_=snapshot(self.root,self.max_files)
        if after!=self.manifest:raise ValueError('source_changed_during_query')
        return {'ok':True,'found':bool(results),'results':results,'consulted':self.manifest,
                'manifest_hash':digest(self.manifest),'source_evidence':self.manifest.evidence,
                'snapshot_identity':digest(self.manifest),'files_considered':len(self.manifest),
                'qualified_symlink_count':sum(bool(e['link_hops']) for e in self.manifest.evidence.values()),
                'rejected_symlink_count':0,'frontend':FRONTEND,'complete':False,'ambiguity':len(decls)>1}
