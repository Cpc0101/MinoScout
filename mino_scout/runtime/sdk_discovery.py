"""Static checks for public SDK namespaces; no user code is imported."""
from __future__ import annotations

import ast


def namespace_findings(tree):
    from mino_scout.runtime.script_exec import _Nexus, _Scout
    from mino_scout.runtime.flow_progress import CaseFlow
    methods = {key: {name for name, member in vars(cls).items()
                     if not name.startswith('_') and callable(member)}
               for key, cls in (('nexus', _Nexus), ('scout', _Scout), ('flow', CaseFlow))}
    methods['flow'].update({'inputs', 'budgets', 'variant_id'})
    findings = []

    class Visitor(ast.NodeVisitor):
        def __init__(self):
            self.bindings = {}

        def namespace(self, node):
            if isinstance(node, ast.Name):
                return self.bindings.get(node.id)
            if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                    and self.bindings.get(node.value.id) == 'case' and node.attr in methods):
                return node.attr
            return None

        def visit_FunctionDef(self, node):
            old = self.bindings
            self.bindings = dict(old)
            args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
            if node.args.vararg:
                args.append(node.args.vararg)
            if node.args.kwarg:
                args.append(node.args.kwarg)
            for arg in args:
                self.bindings.pop(arg.arg, None)
                if arg.arg == 'case':
                    self.bindings[arg.arg] = 'case'
            for statement in node.body:
                self.visit(statement)
            self.bindings = old
            self.bindings.pop(node.name, None)

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_ClassDef(self, node):
            old = self.bindings
            self.bindings = {}
            self.generic_visit(node)
            self.bindings = old
            self.bindings.pop(node.name, None)

        def visit_comprehension_scope(self, node):
            old = self.bindings
            self.bindings = dict(old)
            for generator in node.generators:
                self.clear_target(generator.target)
            self.generic_visit(node)
            self.bindings = old

        visit_ListComp = visit_comprehension_scope
        visit_SetComp = visit_comprehension_scope
        visit_DictComp = visit_comprehension_scope
        visit_GeneratorExp = visit_comprehension_scope

        def clear_target(self, target):
            for part in ast.walk(target):
                if isinstance(part, ast.Name) and isinstance(part.ctx, (ast.Store, ast.Del)):
                    self.bindings.pop(part.id, None)

        def visit_Assign(self, node):
            self.visit(node.value)
            namespace = self.namespace(node.value)
            for target in node.targets:
                self.clear_target(target)
                if isinstance(target, ast.Name) and namespace:
                    self.bindings[target.id] = namespace

        def visit_AnnAssign(self, node):
            if node.value is not None:
                self.visit_Assign(ast.Assign(targets=[node.target], value=node.value))

        def visit_AugAssign(self, node):
            self.visit(node.value)
            self.clear_target(node.target)

        def visit_Delete(self, node):
            for target in node.targets:
                self.clear_target(target)

        def visit_NamedExpr(self, node):
            self.visit_Assign(ast.Assign(targets=[node.target], value=node.value))

        def visit_Lambda(self, node):
            old = self.bindings
            self.bindings = dict(old)
            args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
            for arg in [*args, node.args.vararg, node.args.kwarg]:
                if arg is not None:
                    self.bindings.pop(arg.arg, None)
            self.visit(node.body)
            self.bindings = old

        def visit_uncertain_block(self, node):
            # Branch/loop assignments are not definite namespace aliases.
            assigned = {part.id for part in ast.walk(node)
                        if isinstance(part, ast.Name) and isinstance(part.ctx, (ast.Store, ast.Del))}
            for name in assigned:
                self.bindings.pop(name, None)
            self.generic_visit(node)
            for name in assigned:
                self.bindings.pop(name, None)

        visit_For = visit_uncertain_block
        visit_AsyncFor = visit_uncertain_block
        visit_While = visit_uncertain_block
        visit_Try = visit_uncertain_block
        visit_TryStar = visit_uncertain_block
        visit_With = visit_uncertain_block
        visit_AsyncWith = visit_uncertain_block
        visit_Match = visit_uncertain_block

        def visit_If(self, node):
            self.visit(node.test)
            before = dict(self.bindings)
            for statement in node.body:
                self.visit(statement)
            body = dict(self.bindings)
            self.bindings = before
            for statement in node.orelse:
                self.visit(statement)
            self.bindings = {key: value for key, value in body.items()
                             if self.bindings.get(key) == value}

        def visit_Import(self, node):
            for alias in node.names:
                self.bindings.pop(alias.asname or alias.name.split('.')[0], None)

        def visit_ImportFrom(self, node):
            for alias in node.names:
                self.bindings.pop(alias.asname or alias.name, None)

        def visit_Attribute(self, node):
            namespace = self.namespace(node.value)
            if namespace in methods and not node.attr.startswith('_') and node.attr not in methods[namespace]:
                correction = ('Use case.scout.wait/otp; case.nexus.scout does not exist.'
                              if namespace == 'nexus' and node.attr == 'scout' else
                              f"Available case.{namespace} methods: {', '.join(sorted(methods[namespace]))}")
                findings.append((node.lineno, 'sdk_method_unknown',
                                 f'case.{namespace}.{node.attr} does not exist. {correction}'))
            self.generic_visit(node)

    Visitor().visit(tree)
    return findings
