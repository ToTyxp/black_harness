package home

import (
	"os"
	"slices"
	"strings"
	"testing"
	"time"

	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/runner"
	"bbx-go/vocab"
)

func TestRunnerHomeHandoff(t *testing.T) {
	root, source, config := sandbox(t)
	native := "profile = \"中文\"\nmodel = 'top'\nmodel_reasoning_effort = 'low'\n" +
		"[profiles.\"中文\"]\nmodel = \"selected-model\"\nmodel_reasoning_effort = \"high\"\n" +
		"[profiles.\"中文\".\"嵌套.表\"]\n\"选项\" = true\n[profiles.\"two words\"]\nmodel = \"second-model\"\n" +
		"[profiles.\"fast-lane\"]\nmodel = \"third-model\"\n[model_providers.\"提供商\".http_headers]\n\"X-Custom\" = \"value\"\n" +
		"[unrelated]\nignored = true\n"
	fixtureFile(t, source+"/config.toml", native)
	bin := source + "/packages/codex"
	fixtureFile(t, bin, "fake")
	link := root + "/launcher"
	check(t, os.Symlink(bin, link))
	skill := root + "/.agents/skills/example/SKILL.md"
	fixtureFile(t, skill, "")
	separate := root + "/hidden"
	denied := PoolDeniedPaths(config, map[string]struct{}{source: {}, separate: {}, config + "/codex-home": {}})
	if !slices.Contains(denied, source+"/config.toml") || !slices.Contains(denied, source+"/auth.json") {
		t.Fatal(denied)
	}
	proxy := map[string]string{"HTTP_PROXY": "http://127.0.0.1:8080"}
	home, err := PrepareHome(config, proxy, denied, &link)
	check(t, err)
	rendered := contents(t, home+"/config.toml")
	if strings.Contains(rendered, "ignored") || strings.Contains(rendered, quoted(source)+" = \"none\"") || strings.Contains(rendered, quoted(home)+" = \"none\"") {
		t.Fatalf("unexpected inherited config %s", rendered)
	}
	for _, line := range []string{
		"default_permissions = \"bbx_readonly\"", "GIT_OPTIONAL_LOCKS = \"0\"", "[profiles.\"fast-lane\"]",
		"[profiles.\"中文\".\"嵌套.表\"]", "\"X-Custom\" = \"value\"", "path = " + quoted(skill),
		quoted(config) + " = \"none\"", quoted(separate) + " = \"none\"", "hooks = false", "plugins = false",
	} {
		if !strings.Contains(rendered, line) {
			t.Fatalf("missing %s in %s", line, rendered)
		}
	}
	if contents(t, home+"/.env") != string(ProxySettings(proxy)) {
		t.Fatal("proxy settings not written")
	}
	req := runner.NewTurnRequest(t.Context(), root, root, "fixture")
	req.Model, req.Effort = InheritedModel(home), InheritedEffort(home)
	if req.Model == nil || req.Effort == nil || *req.Model != "selected-model" || *req.Effort != "high" {
		t.Fatal("profile not selected", rendered)
	}
	turn, err := modelpolicy.ResolveRoleTurnPolicy("worker", modelpolicy.Overrides{Model: req.Model, Effort: req.Effort})
	check(t, err)
	if *turn.Model != "selected-model" || *turn.Effort != "high" {
		t.Fatal(turn)
	}
}

func TestPrivateFileSyncAndCache(t *testing.T) {
	_, source, config := sandbox(t)
	fixtureFile(t, source+"/auth.json", "synthetic")
	home, err := PrepareHome(config, nil, nil, nil)
	check(t, err)
	if contents(t, home+"/auth.json") != "synthetic" {
		t.Fatal("missing private copy")
	}
	for _, name := range []string{"auth.json", ".env", "config.toml"} {
		info, err := os.Stat(home + "/" + name)
		check(t, err)
		if info.Mode().Perm() != 0600 {
			t.Fatal(name, info.Mode())
		}
	}
	fixtureFile(t, home+"/auth.json", "newer")
	future := time.Now().Add(time.Hour)
	check(t, os.Chtimes(home+"/auth.json", future, future))
	cache := home + "/" + ModelsCacheFile
	fixtureFile(t, cache, "{\"models\":[]}")
	_, err = PrepareHome(config, nil, nil, nil)
	check(t, err)
	if contents(t, home+"/auth.json") != "newer" || contents(t, cache) != "{\"models\":[]}" {
		t.Fatal("valid cache or newer copy overwritten")
	}
	for _, bad := range []string{"{\"x\":1,\"x\":2}", "[1]", "{", "{\"bad\":1e999}"} {
		fixtureFile(t, cache, bad)
		_, err = PrepareHome(config, nil, nil, nil)
		check(t, err)
		if _, err := os.Stat(cache); !os.IsNotExist(err) {
			t.Fatal("invalid cache retained", err)
		}
	}
	check(t, removeIfPresent(cache))
	t.Setenv("CODEX_HOME", home)
	_, err = PrepareHome(config, nil, nil, nil)
	check(t, err)
}

func TestPreparationFailures(t *testing.T) {
	_, source, config := sandbox(t)
	home := config + "/codex-home"
	prepareFails := func() {
		t.Helper()
		if _, err := PrepareHome(config, nil, nil, nil); err == nil {
			t.Fatal("failure ignored")
		}
	}
	fixtureFile(t, home, "not a directory")
	prepareFails()
	check(t, os.Remove(home))
	check(t, os.Mkdir(source+"/auth.json", 0700))
	prepareFails()
	check(t, os.Remove(source+"/auth.json"))
	for _, name := range []string{".env", "config.toml", ModelsCacheFile} {
		check(t, os.RemoveAll(home+"/"+name))
		check(t, os.Mkdir(home+"/"+name, 0700))
		prepareFails()
		check(t, os.Remove(home+"/"+name))
	}
	fixtureFile(t, source+"/config.toml", "[profiles.bad]\ntimeout=inf\n")
	prepareFails()
	file, err := os.Create(source + "/data")
	check(t, err)
	if err := copyNewer(file, source+"/data/child"); err == nil {
		t.Fatal("ignored target stat failure")
	}
	check(t, file.Close())
	if err := copyNewer(file, source+"/dest"); err == nil {
		t.Fatal("closed source accepted")
	}
	if _, err := regularDigest(file); err == nil {
		t.Fatal("closed approval file accepted")
	}
}

func TestNativeConfigDigest(t *testing.T) {
	root, source, config := sandbox(t)
	digest := func() string {
		t.Helper()
		value, err := NativeConfigDigest(config, []string{"/hidden"})
		check(t, err)
		return value
	}
	before := digest()
	for _, path := range []string{root + "/.agents/skills/local/SKILL.md", config + "/codex-home/skills/copy/SKILL.md", config + "/" + vocab.ApprovalPolicyFilename} {
		fixtureFile(t, path, "{}")
		after := digest()
		if after == before {
			t.Fatalf("digest ignored %s", path)
		}
		before = after
	}
	fixtureFile(t, source+"/config.toml", "model='other'\n[profiles.a]\nitems=[1,2]\n[[profiles.a.rows]]\nkey=true\n")
	if digest() == before {
		t.Fatal("digest ignored native options")
	}
	fixtureFile(t, source+"/config.toml", "[profiles.a]\nlimit=nan\n")
	if _, err := NativeConfigDigest(config, nil); err == nil {
		t.Fatal("non-finite metadata accepted")
	}
	path := config + "/" + vocab.ApprovalPolicyFilename
	check(t, os.Remove(path))
	check(t, os.Mkdir(path, 0700))
	if _, err := NativeConfigDigest(config, nil); err == nil || !strings.Contains(err.Error(), "regular") {
		t.Fatal(err)
	}
	check(t, os.Remove(path))
	check(t, os.Symlink(source, path))
	if _, err := NativeConfigDigest(config, nil); err == nil {
		t.Fatal("approval symlink accepted")
	}
}
