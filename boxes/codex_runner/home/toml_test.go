package home

import (
	"encoding/json"
	"reflect"
	"strings"
	"testing"
)

func TestNativeOptionsRoundTrip(t *testing.T) {
	_, source, _ := sandbox(t)
	fixtureFile(t, source+"/config.toml",
		"# only documented settings are inherited\r\n"+
			"model = \"\"\"\nfirst\\\n  second \"word\"\"\"\" # inline comment\n"+
			"model_reasoning_effort = 'invalid'\n"+
			"profile='unselected'\n"+
			"model_providers = {}\n"+
			"profiles.special.args = [\"\\u4e2d\\n\", 'literal', 1_024, # comment\n 0xFF, 1.25e-3, true,]\n"+
			"profiles.special.settings = {name='a', number=1}\n"+
			"profiles.special.when=2001-02-03\n"+
			"[[profiles.special.list]]\nkey='v'\n"+
			"[profiles.special.list.child]\nactive=false")
	p := nativeDefaults(source)
	if model := InheritedModel(source); model == nil || *model != "firstsecond \"word\"" || InheritedEffort(source) != nil {
		t.Fatal("unexpected model or effort", model)
	}
	var rendered strings.Builder
	check(t, emitTable(&rendered, nil, p))
	got := rendered.String()
	for _, part := range []string{"args = [\"中\\n\", \"literal\", 1024, 255, 0.00125, true]", "[profiles.special.settings]", "when = \"2001-02-03\"", "list = [\"{'key': 'v', 'child': {'active': False}}\"]"} {
		if !strings.Contains(got, part) {
			t.Fatalf("missing %s in %s", part, got)
		}
	}
	if strings.Contains(got, "model_providers") {
		t.Fatal("empty provider table inherited")
	}
	next := parseTOML([]byte(got))
	if next == nil {
		t.Fatal("cannot parse emitted values", got)
	}
	encoded, err := wireValue(next)
	check(t, err)
	if encoded.(map[string]any)["model"] != *InheritedModel(source) {
		t.Fatal("changed model in roundtrip")
	}
}

func TestParseErrorsDiscardWholeDocument(t *testing.T) {
	_, source, _ := sandbox(t)
	for _, invalid := range []string{
		"\xff", "v='unterminated", "v='line\nbreak'", "v=\"\\q\"", "v=\"\\uqqqq\"", "noequals", "v=", "!", "v=1 v=2",
		"'badkey", "[", "[missing", "[dup]\n[dup]", "a=1\n[a.b]", "a=1\n[[a]]", "a=1\na.b.c=2",
		"x=[]\nx=true", "v=[a]", "v=[1 2]", "v={bad}", "v={x=1 x=2}", "v={}\nv.b=1", "a=01", "v=1_.0",
	} {
		fixtureFile(t, source+"/config.toml", "model='ignored'\n"+invalid)
		if value := InheritedModel(source); value != nil {
			t.Errorf("accepted %q", invalid)
		}
	}
}

func TestRejectNonFiniteNestedTOML(t *testing.T) {
	for _, data := range []string{"model = [nan]", "[profiles.default]\nfield=-inf", "[profiles.a]\nlimit=inf"} {
		p := parseTOML([]byte(data))
		if p == nil {
			t.Fatal(data)
		}
		if err := emitTable(&strings.Builder{}, nil, p); err == nil || !strings.Contains(err.Error(), "Non-finite") {
			t.Fatal(data, err)
		}
	}
}

func TestTemporalAndDictionaryValues(t *testing.T) {
	_, source, config := sandbox(t)
	fixtureFile(t, source+"/config.toml",
		"model='demo'\nprofile='special'\n[profiles.special]\n"+
			"timestamp=2020-12-31T14:33:24Z\ndate=2020-01-02\ntime=12:33:21.123\n"+
			"local=2020-12-31 14:33:24\nline=[{value='something',flag=true,count=2,data=[1,2]}]\n"+
			"[[profiles.special.items]]\nname='two'\nn=2\n"+
			"[[profiles.special.items.options]]\nkey=false")
	home, err := PrepareHome(config, nil, nil, nil)
	check(t, err)
	configText := contents(t, home+"/config.toml")
	for _, line := range []string{
		"timestamp = \"2020-12-31 14:33:24+00:00\"", "date = \"2020-01-02\"", "time = \"12:33:21.123000\"",
		"local = \"2020-12-31 14:33:24\"",
		"line = [\"{'value': 'something', 'flag': True, 'count': 2, 'data': [1, 2]}\"]",
		"items = [\"{'name': 'two', 'n': 2, 'options': [{'key': False}]}\"]",
	} {
		if !strings.Contains(configText, line) {
			t.Fatalf("missing %s in %s", line, configText)
		}
	}
	if _, err := NativeConfigDigest(config, nil); err == nil || err.Error() != "Object of type date is not JSON serializable" {
		t.Fatalf("expected date serialization failure, got %v", err)
	}
	fixtureFile(t, source+"/config.toml", "[profiles.special]\ntimes=[01:02:03]")
	if _, err := NativeConfigDigest(config, nil); err == nil || err.Error() != "Object of type time is not JSON serializable" {
		t.Fatalf("expected time serialization failure, got %v", err)
	}
}

// The source and the emitted private profile must both agree with the
// original loader. Its text reader applies universal newline handling.
func TestNativeInheritance(t *testing.T) {
	var fixture struct {
		Inheritance []struct {
			Name, Input, Rendered string
			Model, Effort         *string
		}
	}
	check(t, json.Unmarshal([]byte(contents(t, "../../../tests/fixtures/runnerhome.json")), &fixture))
	if len(fixture.Inheritance) == 0 {
		t.Fatal("missing native profile cases")
	}
	for _, tc := range fixture.Inheritance {
		t.Run(tc.Name, func(t *testing.T) {
			_, source, config := sandbox(t)
			fixtureFile(t, source+"/config.toml", tc.Input)
			private, err := PrepareHome(config, nil, nil, nil)
			check(t, err)
			for _, dir := range []string{source, private} {
				if !reflect.DeepEqual(InheritedModel(dir), tc.Model) || !reflect.DeepEqual(InheritedEffort(dir), tc.Effort) {
					t.Errorf("model or effort mismatch for %q", dir)
				}
			}
			text := contents(t, private+"/config.toml")
			_, settings, header := strings.Cut(text, "check_for_update_on_startup = false\n")
			own, _, footer := strings.Cut(settings, "[agents]\n")
			if !header || !footer || own != tc.Rendered {
				t.Errorf("inherited %q, want %q", own, tc.Rendered)
			}
		})
	}
}
