package pysource_test

import (
	"fmt"
	"testing"

	"bbx-go/contracts/primitives/pysource"
)

// Expected messages and locations come from check_python_syntax_batch
// at 34b70c13. A zero line here denotes a valid source.
type syntaxExample struct {
	source  string
	line    int
	message string
}

func checkSyntaxExamples(t *testing.T, cases []syntaxExample) {
	t.Helper()
	const path = "lib/module.py"
	for _, tc := range cases {
		err := pysource.CheckPythonSyntaxBatch(map[string][]byte{path: []byte(tc.source)})
		if tc.line == 0 {
			if err != nil {
				t.Errorf("rejected %q: %v", tc.source, err)
			}
			continue
		}
		want := fmt.Sprintf("%s (module.py, line %d)", tc.message, tc.line)
		e, ok := err.(*pysource.SyntaxError)
		if !ok || e.Filename != path || e.Line != tc.line || e.Message != tc.message || e.Error() != want {
			t.Errorf("%q: got %#v (%v), want %q", tc.source, err, err, want)
		}
	}
}

func TestPythonSignatureDiagnostics(t *testing.T) {
	checkSyntaxExamples(t, []syntaxExample{
		{"def draw", 1, "expected '('"},
		{"def draw:\n    pass", 1, "expected '('"},
		{"def 1(): pass", 1, "invalid syntax"},
		{"def f(,): pass", 1, "invalid syntax"},
		{"def f(1): pass", 1, "invalid syntax"},
		{"def f(a=1,b): pass", 1, "parameter without a default follows parameter with a default"},
		{"def f(a=): pass", 1, "expected default value expression"},
		{"def f(a:int=): pass", 1, "expected default value expression"},
		{"def f(x:): pass", 1, "invalid syntax"},
		{"def f(x y): pass", 1, "invalid syntax"},
		{"def f(*): pass", 1, "named arguments must follow bare *"},
		{"def f(**): pass", 1, "invalid syntax"},
		{"def f(/, x): pass", 1, "at least one argument must precede /"},
		{"def f(x, /, /, y): pass", 1, "/ may appear only once"},
		{"def f(*x, /): pass", 1, "/ must be ahead of *"},
		{"def f(x, /y): pass", 1, "invalid syntax"},
		{"def f(*a, *b): pass", 1, "* argument may appear only once"},
		{"def f(*args = 1): pass", 1, "var-positional argument cannot have default value"},
		{"def f(**kwargs=0): pass", 1, "var-keyword argument cannot have default value"},
		{"def f(**extras, x): pass", 1, "arguments cannot follow var-keyword argument"},
		{"def f(Å, Å): pass", 1, "duplicate argument 'Å' in function definition"},
		{"def f(x,\n x): return x", 2, "duplicate argument 'x' in function definition"},
		{"def f() ->: pass", 1, "expected ':'"},
		{"def f(a, /, b:int=1, *, c, **kw) -> int: return a + b", 0, ""},
		{"def f(x=lambda a,b: a + b): return x()", 0, ""},
		{"def f(x=1, /, a=2, b): pass", 1, "invalid syntax"},
		{"def f(x=1,x): pass", 1, "parameter without a default follows parameter with a default"},
		{"def f(x, /, y=2, z): pass", 1, "parameter without a default follows parameter with a default"},
		{"def f(x=1, /, b): pass", 1, "parameter without a default follows parameter with a default"},
		{"def f(x=1, /, y=2, *, z): pass", 0, ""},
	})
}

func TestPythonBlockDiagnostics(t *testing.T) {
	checkSyntaxExamples(t, []syntaxExample{
		{"if enabled:\npass", 2, "expected an indented block after 'if' statement on line 1"},
		{"def use():\n", 1, "expected an indented block after function definition on line 1"},
		{"class Task:\n", 1, "expected an indented block after class definition on line 1"},
		{"async def f():\n    async for x in xs:\n", 2, "expected an indented block after 'for' statement on line 2"},
		{"match value:\n", 1, "expected an indented block after 'match' statement on line 1"},
		{"match value:\n    case x:\n", 2, "expected an indented block after 'case' statement on line 2"},
		{"if (\n ok\n ):\npass", 4, "expected an indented block after 'if' statement on line 1"},
		{"if: pass", 1, "invalid syntax"},
		{"class: pass", 1, "invalid syntax"},
		{"try x: pass", 1, "expected ':'"},
		{"for x: pass", 1, "invalid syntax"},
		{"if value: pass\nelse: pass\nelif other: pass", 3, "'elif' block follows an 'else' block"},
		{"else: pass", 1, "invalid syntax"},
		{"@decorator", 1, "invalid syntax"},
		{"match x: pass", 1, "invalid syntax"},
		{"match x:\n    pass", 2, "invalid syntax"},
		{"case _: pass", 1, "invalid syntax"},
		{"def f():\n    if True: pass\n    elif b: pass\n    else: pass", 0, ""},
		{"match x:\n    case _: pass", 0, ""},
		{"try: pass", 1, "expected 'except' or 'finally' block"},
		{"try: pass\nelse: pass", 2, "expected 'except' or 'finally' block"},
		{"try: pass\nnext()", 2, "expected 'except' or 'finally' block"},
		{"except E: pass", 1, "invalid syntax"},
		{"try: pass\nfinally: pass", 0, ""},
		{"if (\n x\n ):\n", 3, "expected an indented block after 'if' statement on line 1"},
		{"def f(\n a\n ):\n", 3, "expected an indented block after function definition on line 1"},
		{"def f(\n a\n ):\npass", 4, "expected an indented block after function definition on line 1"},
		{"if True:\n    pass\n  return 2", 3, "unindent does not match any outer indentation level"},
		{"try: pass\nexcept* E:\n", 2, "expected an indented block after 'except*' statement on line 2"},
		{"if x:\n    pass\n        work()", 3, "unexpected indent"},
		{"if x:\n    pass\n    if y:\n        pass\n    next()", 0, ""},
	})
}

func TestPythonStatementScopeDiagnostics(t *testing.T) {
	checkSyntaxExamples(t, []syntaxExample{
		{"nonlocal key", 1, "nonlocal declaration not allowed at module level"},
		{"if flag:\n    nonlocal x", 2, "nonlocal declaration not allowed at module level"},
		{"def f(): nonlocal key", 1, "no binding for nonlocal 'key' found"},
		{"class Config: nonlocal value", 1, "no binding for nonlocal 'value' found"},
		{"return item", 1, "'return' outside function"},
		{"return return", 1, "invalid syntax"},
		{"def f(): return return", 1, "invalid syntax"},
		{"def f(): yield return", 1, "invalid syntax"},
		{"await serve()", 1, "'await' outside function"},
		{"def f(): await serve()", 1, "'await' outside async function"},
		{"class C: await serve()", 1, "'await' outside function"},
		{"async for x in items: pass", 1, "'async for' outside async function"},
		{"async with resource: pass", 1, "'async with' outside async function"},
		{"async if x: pass", 1, "invalid syntax"},
		{"continue", 1, "'continue' not properly in loop"},
		{"break", 1, "'break' outside loop"},
		{"pass value", 1, "invalid syntax"},
		{"x = 0;;", 1, "invalid syntax"},
		{"if True: if ready: pass", 1, "invalid syntax"},
		{"from pkg import x,", 1, "trailing comma not allowed without surrounding parentheses"},
		{"import x,", 1, "invalid syntax"},
		{"async def f():\n    async for x in items:\n        await emit(x)", 0, ""},
		{"def f(x):\n    def g():\n        nonlocal x\n        return x\n    return g", 0, ""},
		{"from pkg import (x,y,)", 0, ""},
		{"for i in seq: continue", 0, ""},
		{"def f():\n    try: pass\n    except* E: return 1", 3, "'break', 'continue' and 'return' cannot appear in an except* block"},
		{"for i in seq:\n    try: pass\n    except* E: continue", 3, "'break', 'continue' and 'return' cannot appear in an except* block"},
		{"try: pass\nexcept* ValueError:\n    for x in items: break", 0, ""},
		{"def inspect_case():\n    return wrap(a if yes else pass)\n", 2, "expected expression after 'else', but statement is given"},
		{"def build():\n    return f(x if c else return 3)\n", 2, "expected expression after 'else', but statement is given"},
		{"def f(): return wrap(return 1)", 1, "invalid syntax"},
		{"def f(): return [pass]", 1, "invalid syntax"},
		{"def f():\n    return item if ok else default", 0, ""},
		{"out = [x if ready else for x in xs]", 1, "expected expression after 'else', but statement is given"},
		{"out = [x if ready else y for x in xs]", 0, ""},
		{"async def f(): return await build()", 0, ""},
		{"def f(): yield from rest", 0, ""},
		{"def f(): return (yield item)", 0, ""},
	})
}

func TestPythonOperandDiagnostics(t *testing.T) {
	checkSyntaxExamples(t, []syntaxExample{
		{"x = 3\nout =", 2, "invalid syntax"},
		{"x = 2 * * 3", 1, "invalid syntax"},
		{"x = left right", 1, "invalid syntax"},
		{"emit(,)", 1, "invalid syntax"},
		{"emit(title=)", 1, "expected argument value expression"},
		{"emit(nested(k=,), end=True)", 1, "expected argument value expression"},
		{"emit(\n tag=\n )", 2, "expected argument value expression"},
		{"data = [key=]", 1, "invalid syntax"},
		{"pair = (key=)", 1, "invalid syntax"},
		{"outer((key=))", 1, "invalid syntax"},
		{"emit(1=)", 1, "expression cannot contain assignment, perhaps you meant \"==\"?"},
		{"x if ready else", 1, "expected expression after 'else', but statement is given"},
		{"f(x if ready else, value)", 1, "expected expression after 'else', but statement is given"},
		{"x = [x if ready else]", 1, "expected expression after 'else', but statement is given"},
		{"x = (x if ok else\n )", 2, "expected expression after 'else', but statement is given"},
		{"x = (left +)", 1, "invalid syntax"},
		{"def f(value): return emit(tag=value if value else None)", 0, ""},
		{"left = x = 2", 0, ""},
		{"def f(): return table['attr']", 0, ""},
		{"emit((item)=)", 1, "expression cannot contain assignment, perhaps you meant \"==\"?"},
		{"f(item.name=)", 1, "expression cannot contain assignment, perhaps you meant \"==\"?"},
		{"f(a=1,b=)", 1, "expected argument value expression"},
		{"x = (value\n  =)", 2, "invalid syntax"},
		{"emit(\n obj.name=\n )", 2, "expression cannot contain assignment, perhaps you meant \"==\"?"},
		{"out = [x if ready else, elt]", 1, "expected expression after 'else', but statement is given"},
		{"f(x if ready else\n , rest)", 2, "expected expression after 'else', but statement is given"},
		{"f(else)", 1, "invalid syntax"},
		{"f(True=)", 1, "cannot assign to True"},
		{"obj.method(title=)", 1, "expected argument value expression"},
		{"thing[0](key=)", 1, "expected argument value expression"},
		{"f()(**opts, key=)", 1, "expected argument value expression"},
		{"(handler)(key=)", 1, "expected argument value expression"},
		{"f(key=\n ,other=2)", 1, "expected argument value expression"},
		{"z = 0x12.5", 1, "invalid syntax"},
		{"def report(): return emit(item=ok)", 0, ""},
	})
}

func TestPythonHandlerDiagnostics(t *testing.T) {
	checkSyntaxExamples(t, []syntaxExample{
		{"try: pass\nexcept*: pass", 2, "expected one or more exception types"},
		{"try: pass\nexcept E: pass\nexcept* Other: pass", 3, "cannot have both 'except' and 'except*' on the same 'try'"},
		{"try: pass\nexcept: pass\nexcept E: pass", 2, "default 'except:' must be last"},
		{"try: pass\nexcept A, B as e: pass", 2, "multiple exception types must be parenthesized when using 'as'"},
		{"try: pass\nexcept as e: pass", 2, "invalid syntax"},
		{"try: pass\nexcept E as: pass", 2, "invalid syntax"},
		{"try: pass\nexcept (E,F) as obj.name: pass", 2, "cannot use except statement with attribute"},
		{"try: pass\nexcept E as item[0]: pass", 2, "cannot use except statement with subscript"},
		{"try: pass\nexcept* E as obj.name: pass", 2, "cannot use except* statement with attribute"},
		{"try: pass\nexcept A, B: pass", 0, ""},
		{"try: pass\nexcept (A, B) as e: pass", 0, ""},
		{"try: pass\nexcept* ValueError:\n    for x in items: break", 0, ""},
		{"try: pass\nexcept E as 3: pass", 2, "cannot use except statement with literal"},
		{"try: pass\nexcept E as None: pass", 2, "cannot use except statement with None"},
		{"try: pass\nexcept E as 'str': pass", 2, "cannot use except statement with literal"},
		{"try: pass\nexcept E as target(): pass", 2, "cannot use except statement with function call"},
		{"try: pass\nexcept E as a, b: pass", 2, "invalid syntax"},
		{"try: pass\nexcept E as a + b: pass", 2, "cannot use except statement with expression"},
		{"try: pass\nexcept E as (a,b): pass", 2, "cannot use except statement with tuple"},
		{"try: pass\nexcept E as [x]: pass", 2, "cannot use except statement with list"},
		{"try: pass\nexcept E as (x): pass", 2, "cannot use except statement with name"},
		{"try: pass\nexcept* X,Y as exc: pass", 2, "multiple exception types must be parenthesized when using 'as'"},
		{"try: pass\nexcept* as exc: pass", 2, "invalid syntax"},
		{"try: pass\nexcept Exception, TypeError as e: pass", 2, "multiple exception types must be parenthesized when using 'as'"},
	})
}

func TestPythonAssignmentDiagnostics(t *testing.T) {
	checkSyntaxExamples(t, []syntaxExample{
		{"if x = 1: pass", 1, "invalid syntax. Maybe you meant '==' or ':=' instead of '='?"},
		{"while index = 2: pass", 1, "invalid syntax. Maybe you meant '==' or ':=' instead of '='?"},
		{"@x=1\ndef f(): return 2", 1, "invalid syntax. Maybe you meant '==' or ':=' instead of '='?"},
		{"1 = item", 1, "cannot assign to literal here. Maybe you meant '==' instead of '='?"},
		{"'code' = v", 1, "cannot assign to literal here. Maybe you meant '==' instead of '='?"},
		{"None = item", 1, "cannot assign to None"},
		{"True = status", 1, "cannot assign to True"},
		{"call(=v)", 1, "invalid syntax"},
		{"x = = 1", 1, "invalid syntax"},
		{"if x == 2: pass", 0, ""},
		{"if x := f(): pass", 0, ""},
		{"left = x = 2", 0, ""},
		{"if state = : pass", 1, "invalid syntax"},
		{"if 1 = 2: pass", 1, "cannot assign to literal here. Maybe you meant '==' instead of '='?"},
		{"if x.y = 1: pass", 1, "cannot assign to attribute here. Maybe you meant '==' instead of '='?"},
		{"if (x = 1): pass", 1, "invalid syntax. Maybe you meant '==' or ':=' instead of '='?"},
		{"if x = 1 and y: pass", 1, "invalid syntax. Maybe you meant '==' or ':=' instead of '='?"},
		{"if x, y = 1, 2: pass", 1, "invalid syntax"},
		{"@obj.name=1\ndef f(): pass", 1, "cannot assign to attribute here. Maybe you meant '==' instead of '='?"},
		{"False = y", 1, "cannot assign to False"},
		{"ok=1; 0=x", 1, "cannot assign to literal here. Maybe you meant '==' instead of '='?"},
		{"f'abc' = q", 1, "cannot assign to f-string expression here. Maybe you meant '==' instead of '='?"},
		{"b'abc'=v", 1, "cannot assign to literal here. Maybe you meant '==' instead of '='?"},
		{"if foo: pass\nelif x = 1: pass", 2, "invalid syntax. Maybe you meant '==' or ':=' instead of '='?"},
		{"if (x := 1): pass", 0, ""},
		{"if (run(mode=1)): pass", 0, ""},
		{"if (handler)(x=1): pass", 0, ""},
		{"if ((x == value)): pass", 0, ""},
		{"return = 1", 1, "invalid syntax"},
		{"if True = item: pass", 1, "invalid syntax"},
	})
}
