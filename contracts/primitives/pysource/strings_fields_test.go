package pysource

import "testing"

func TestParsedReplacementFields(t *testing.T) {
	const source = "result = f'''{{skip}}\n{cost(x):>{width}}\n{f'{inner}'}'''\nplain = '{text}'\nlabel = t'{name}'\n"
	statements, err := scan(source)
	if err != nil || len(statements) != 3 {
		t.Fatalf("scan %v: %v", statements, err)
	}
	fields := statements[0].tokens[2].interpolations
	if len(fields) != 3 {
		t.Fatalf("unexpected fields: %+v", fields)
	}
	if arg := fields[0]; len(arg) != 4 || arg[0].name != "cost" || arg[0].depth != 0 || arg[2].name != "x" || arg[2].depth != 1 || arg[2].line != 2 {
		t.Fatalf("call: %+v", arg)
	}
	if width := fields[1]; len(width) != 1 || width[0].name != "width" || width[0].depth != 0 || width[0].line != 2 {
		t.Fatalf("format width: %+v", width)
	}
	if len(fields[2]) != 1 || len(fields[2][0].interpolations) != 1 {
		t.Fatalf("nested: %+v", fields[2])
	}
	if inner := fields[2][0].interpolations[0]; len(inner) != 1 || inner[0].name != "inner" || inner[0].line != 3 || inner[0].depth != 0 {
		t.Fatalf("inner: %+v", inner)
	}
	if len(statements[1].tokens[2].interpolations) != 0 {
		t.Fatal("plain text became a read")
	}
	if groups := statements[2].tokens[2].interpolations; len(groups) != 1 || len(groups[0]) != 1 || groups[0][0].name != "name" || groups[0][0].line != 5 {
		t.Fatalf("template: %+v", groups)
	}
}
