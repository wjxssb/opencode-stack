"""Read-only Python compiler-AST graph; lexical edges, never runtime completeness.

No import/execution of indexed source, Jedi, LSP disk cache, or persistent index.
The collector is shared with the earlier qualified Python AST implementation.
"""
import ast
from dataclasses import dataclass
from pathlib import Path
from .python import _Collector, _Edges
from .snapshot import digest, snapshot

FRONTEND='python-stdlib-ast/2-fallback-not-primary'

@dataclass(frozen=True)
class Declaration:
    name:str
    module_path:Path
    line:int
    symbol_id:str
    qualified_name:str
    kind:str

class PyGraph:
    def __init__(self, root, max_files=4000):
        self.root=Path(root).resolve(strict=True)
        self.max_files=max_files
        self.manifest=None
        self.symbols={};self.edges=[];self.unknowns=[]
        self.refresh()

    def refresh(self):
        manifest,texts=snapshot(self.root,self.max_files)
        if manifest==self.manifest:return
        collectors=[];unknowns=[]
        for rel,raw in texts.items():
            if not rel.endswith('.py'):continue
            try:collectors.append(_Collector(rel,ast.parse(raw,filename=rel,type_comments=True),str(self.root)))
            except (SyntaxError,UnicodeError,ValueError):unknowns.append({'kind':'parse_error','path':rel})
        targets={};symbols={}
        for collector in collectors:
            for symbol in collector.symbols:
                symbols[symbol['symbol_id']]=symbol
                targets.setdefault(symbol['qualified_name'],[]).append(symbol)
        edges=[]
        for collector in collectors:
            extracted=_Edges(collector,targets);edges.extend(extracted.edges);unknowns.extend(extracted.unknowns)
        after,_=snapshot(self.root,self.max_files)
        if after!=manifest:raise ValueError('source_changed_during_parse')
        self.manifest,self.symbols,self.edges,self.unknowns=manifest,symbols,edges,unknowns

    def declarations(self, name):
        self.refresh()
        return [Declaration(n['name'],self.root/n['path'],n['line'],n['symbol_id'],n['qualified_name'],n['kind'])
                for n in self.symbols.values() if n['kind'] in ('function','class') and name in (n['name'],n['qualified_name'],n['symbol_id'])]

    def _rel(self, path):
        try:return str(Path(path).resolve().relative_to(self.root))
        except ValueError:return None

    def _node(self, identity):
        n=self.symbols[identity]
        return {'name':n['name'],'qualified_name':n['qualified_name'],'kind':n['kind'],
                'file':n['path'],'line':n['line'],'symbol_id':identity}

    def callers(self, decl):
        return {(self.symbols[e['source']]['name'],e['path'],e['line']) for e in self.edges
                if e['kind']=='call' and e['target']==decl.symbol_id}

    def callees(self, decl):
        names={self.symbols[e['target']]['name'] for e in self.edges if e['kind']=='call' and e['source']==decl.symbol_id}
        unknown=sum(u.get('source')==decl.symbol_id for u in self.unknowns)
        return names,unknown

    def references(self, decl):
        return [{'file':e['path'],'line':e['line'],'column':e['column']} for e in self.edges
                if e['kind']=='reference' and e['target']==decl.symbol_id]

    def impact_nodes(self, decl, depth=2):
        seen={decl.symbol_id};frontier={decl.symbol_id};out=[]
        for level in range(1,depth+1):
            nxt=set()
            for e in self.edges:
                if e['kind']=='call' and e['target'] in frontier and e['source'] not in seen:
                    seen.add(e['source']);nxt.add(e['source']);out.append({**self._node(e['source']),'depth':level})
            frontier=nxt
        return out

    def impact(self, decl, depth=2):
        return {(n['name'],n['file']) for n in self.impact_nodes(decl,depth)}

    def path(self, start, finish, depth=6):
        if start.symbol_id==finish.symbol_id:return [self._node(start.symbol_id)]
        queue=[(start.symbol_id,[])];seen={start.symbol_id}
        for _ in range(depth):
            nxt=[]
            for source,chain in queue:
                for edge in self.edges:
                    target=edge['target']
                    if edge['kind']!='call' or edge['source']!=source or target in seen:continue
                    route=chain+[self._node(target)]
                    if target==finish.symbol_id:return route
                    seen.add(target);nxt.append((target,route))
            queue=nxt
        return None

    def file_hashes(self, paths):
        return {self._rel(p):self.manifest[self._rel(p)] for p in set(paths) if self._rel(p) in self.manifest}

    def context(self, name, to=None, depth=2, limit=2):
        decls=self.declarations(name)
        results=[]
        for d in decls[:limit]:
            callers=[{**self._node(e['source']),'call_line':e['line']} for e in self.edges if e['kind']=='call' and e['target']==d.symbol_id]
            callees=[self._node(e['target']) for e in self.edges if e['kind']=='call' and e['source']==d.symbol_id]
            unknown=[u for u in self.unknowns if u.get('source')==d.symbol_id or u.get('kind')=='parse_error']
            row={'name':d.name,'kind':d.kind,'definition':self._node(d.symbol_id),'callers':callers,'callees':callees,
                 'references':self.references(d),'impact':self.impact_nodes(d,depth),'unknowns':unknown}
            if to:
                target=self.declarations(to)
                row['path']=self.path(d,target[0]) if len(target)==1 else None
                row['path_status']='resolved' if row['path'] is not None else 'UNKNOWN'
            results.append(row)
        after,_=snapshot(self.root,self.max_files)
        if after!=self.manifest:raise ValueError('source_changed_during_query')
        return {'ok':True,'found':bool(results),'results':results,'consulted':self.manifest,
                'manifest_hash':digest(self.manifest),'frontend':FRONTEND,'complete':False,
                'ambiguity':len(decls)>1,'unknowns':self.unknowns[:30]}
