"""AST guard against QGIS lifecycle calls in individual test modules.

Run: python -m unittest dem_map_sheets.tests.test_qgis_init_guard
"""
import ast
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest


LIFECYCLE_METHODS = {"initQgis", "exitQgis"}
APP_CLASS = "QgsApplication"
ALLOWED_HELPER = Path("dem_map_sheets/tests/qgis_test_runtime.py")
SCAN_ROOTS = ("dem_map_sheets/tests", "validation")


class AliasScope:
    def __init__(self, parent=None, class_body=False):
        self.parent = parent
        self.class_body = class_body
        self.bindings = defaultdict(list)
        self.declared_elsewhere = set()

    def resolves_qgis_alias(self, name, position):
        scope = self
        while scope is not None:
            if name in scope.declared_elsewhere:
                return False
            if name in scope.bindings:
                bindings = scope.bindings[name]
                return (len(bindings) == 1 and bindings[0] is not None
                        and (scope is not self or bindings[0] < position))
            scope = scope.parent
        return False


class LifecycleCalls(ast.NodeVisitor):
    def __init__(self):
        self.scope = AliasScope()
        self.calls = []

    def visit_Call(self, node):
        self.calls.append((self.scope, node))
        self.generic_visit(node)

    def visit_ImportFrom(self, node):
        for alias in node.names:
            name = alias.asname or alias.name
            if node.level == 0 and node.module == "qgis.core" and alias.name == APP_CLASS:
                self.scope.bindings[name].append((node.lineno, node.col_offset))
            else:
                self.scope.bindings[name].append(None)

    def visit_Import(self, node):
        for alias in node.names:
            self.scope.bindings[alias.asname or alias.name.split(".")[0]].append(None)

    def visit_Name(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.scope.bindings[node.id].append(None)

    def visit_Global(self, node):
        self.scope.declared_elsewhere.update(node.names)

    visit_Nonlocal = visit_Global

    def visit_ExceptHandler(self, node):
        if node.name:
            self.scope.bindings[node.name].append(None)
        self.generic_visit(node)

    def visit_MatchAs(self, node):
        if node.name:
            self.scope.bindings[node.name].append(None)
        self.generic_visit(node)

    visit_MatchStar = visit_MatchAs

    def visit_MatchMapping(self, node):
        if node.rest:
            self.scope.bindings[node.rest].append(None)
        self.generic_visit(node)

    def visit_body(self, body, parameters=(), class_body=False):
        outer = self.scope
        parent = outer.parent if outer.class_body else outer
        self.scope = AliasScope(parent, class_body=class_body)
        for parameter in parameters:
            self.scope.bindings[parameter.arg].append(None)
        for node in body:
            self.visit(node)
        for name in self.scope.declared_elsewhere.intersection(self.scope.bindings):
            ancestor = parent
            while ancestor is not None:
                ancestor.bindings[name].append(None)
                ancestor = ancestor.parent
        self.scope = outer

    def visit_function(self, node):
        arguments = node.args
        parameters = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
        parameters.extend(arg for arg in (arguments.vararg, arguments.kwarg) if arg)
        self.visit(arguments)
        if isinstance(node, ast.Lambda):
            self.visit_body([node.body], parameters)
            return
        self.scope.bindings[node.name].append(None)
        for expression in [*node.decorator_list, node.returns]:
            if expression is not None:
                self.visit(expression)
        self.visit_body(node.body, parameters)

    visit_FunctionDef = visit_AsyncFunctionDef = visit_Lambda = visit_function

    def visit_ClassDef(self, node):
        self.scope.bindings[node.name].append(None)
        for expression in [*node.decorator_list, *node.bases, *node.keywords]:
            self.visit(expression)
        self.visit_body(node.body, class_body=True)

    def visit_comprehension_expression(self, node):
        first, *remaining = node.generators
        self.visit(first.iter)
        result = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
        self.visit_body([first.target, *first.ifs, *remaining, *result])

    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = (
        visit_comprehension_expression
    )


def find_direct_lifecycle_calls(source):
    """Return (line, call) for direct lifecycle operations and unambiguous aliases."""
    visitor = LifecycleCalls()
    visitor.visit(ast.parse(source))
    findings = []
    for scope, node in visitor.calls:
        func = node.func
        if isinstance(func, ast.Name):
            if func.id == APP_CLASS or scope.resolves_qgis_alias(
                    func.id, (func.lineno, func.col_offset)):
                findings.append((node.lineno, APP_CLASS))
        elif isinstance(func, ast.Attribute):
            if func.attr == APP_CLASS or func.attr in LIFECYCLE_METHODS:
                findings.append((node.lineno, func.attr))
    return sorted(findings)


def repository_violations(root):
    violations = []
    for folder in SCAN_ROOTS:
        for path in sorted((root / folder).rglob("*.py")):
            relative = path.relative_to(root)
            if relative == ALLOWED_HELPER:
                continue
            for line, call in find_direct_lifecycle_calls(path.read_text(encoding="utf-8")):
                violations.append(f"{relative.as_posix()}:{line}: {call}")
    return violations


class QGISInitializationGuardTests(unittest.TestCase):
    def test_rejects_direct_constructor(self):
        self.assertEqual(find_direct_lifecycle_calls("x = QgsApplication([], False)"),
                         [(1, "QgsApplication")])

    def test_rejects_qualified_constructor(self):
        self.assertEqual(find_direct_lifecycle_calls(
            'x = qgis.core.QgsApplication([], False)'), [(1, 'QgsApplication')])

    def test_rejects_init_and_exit(self):
        self.assertEqual(find_direct_lifecycle_calls("app.initQgis()\napp.exitQgis()"),
                         [(1, "initQgis"), (2, "exitQgis")])

    def test_allows_comments_strings_and_instance_lookup(self):
        self.assertEqual(find_direct_lifecycle_calls(
            '# QgsApplication([], False)\ns = "initQgis()"\n'
            'app = QgsApplication.instance()'), [])

    def test_qgis_aliases_resolve_in_their_lexical_scopes(self):
        self.assertEqual(find_direct_lifecycle_calls(
            "from qgis.core import QgsApplication as QA\n"
            "QA([], False)\n"
            "def nested():\n"
            "    QA([], False)\n"
            "def local():\n"
            "    from qgis.core import QgsApplication as Other\n"
            "    Other([], False)\n"
            "Other([], False)\n"
        ), [(2, APP_CLASS), (4, APP_CLASS), (7, APP_CLASS)])

    def test_ignores_unrelated_or_shadowed_aliases(self):
        self.assertEqual(find_direct_lifecycle_calls(
            "from outside import QgsApplication as Unrelated\n"
            "Unrelated()\n"
            "from qgis.core import QgsApplication as QA\n"
            "other.QA()\n"
            "QA.instance()\n"
            "def parameter(QA):\n"
            "    QA()\n"
            "def assignment():\n"
            "    QA = other.callable\n"
            "    QA()\n"
            "def rebound():\n"
            "    from qgis.core import QgsApplication as Local\n"
            "    Local = other.callable\n"
            "    Local()\n"
            "class C:\n"
            "    from qgis.core import QgsApplication as ClassAlias\n"
            "    def method(self):\n"
            "        ClassAlias()\n"
            "[QA() for QA in factories]\n"
        ), [])

    def test_scan_exempts_only_the_canonical_helper(self):
        aliases = [
            ALLOWED_HELPER.parent / "nested" / ALLOWED_HELPER.name,
            Path("validation") / ALLOWED_HELPER.name,
        ]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for relative in [ALLOWED_HELPER, *aliases]:
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("QgsApplication([], False)\n", encoding="utf-8")
            self.assertEqual(repository_violations(root), [
                f"{relative.as_posix()}:1: QgsApplication" for relative in aliases
            ])

    def test_repository_test_modules(self):
        root = Path(__file__).resolve().parents[2]
        violations = repository_violations(root)
        self.assertEqual(violations, [], "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
