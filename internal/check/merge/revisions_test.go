package merge

import (
	"fmt"
	"io"
	"strings"
	"testing"
)

// The side fork predates the accepted base. Its first parent is excluded
// even though that parent is not the base commit itself.
func TestRevisionMetadataAndBoundary(t *testing.T) {
	r := newRepo(t)
	root := r.commit("origin")
	r.git("branch", "side")
	base := r.commit("base")
	r.git("branch", "target")
	main := r.commit("main")
	r.git("switch", "-q", "side")
	r.git("commit", "--allow-empty", "-qm", "side")
	side := r.git("rev-parse", "HEAD")
	r.git("switch", "-q", "main")
	r.git("merge", "--no-ff", "-qm", "joined", "side")
	head := r.git("rev-parse", "HEAD")
	parents := map[string]string{root: "", base: root, main: base, side: root, head: main}
	for _, target := range []string{"", "target", head} {
		args := []string{"rev-list", "--reverse", "--topo-order", head}
		if target != "" {
			args = append(args, "^"+target)
		}
		var want, got strings.Builder
		for _, id := range strings.Fields(r.git(args...)) {
			tree := r.git("rev-parse", id+"^{tree}")
			fmt.Fprintf(&want, "%s %s %s %s\n", id, tree, parents[id], head)
		}
		h := History{Workers: 3, Output: &got, Visit: func(task Revision, w io.Writer) error {
			_, err := fmt.Fprintf(w, "%s %s %s %s\n", task.ID, task.Tree, task.Parent, task.Head)
			return err
		}}
		finals := 0
		err := Check(r.root, r.env, target, h, func(id string) error {
			finals++
			if id != head {
				t.Fatal(id)
			}
			return nil
		})
		if err != nil || finals != 1 || got.String() != want.String() {
			t.Fatalf("base=%q final=%d err=%v\ngot %q\nwant %q", target, finals, err, got.String(), want.String())
		}
	}
}

func TestRejectDamagedHistory(t *testing.T) {
	hash := func(s string) string { return strings.Repeat(s, 40) }
	a, b, c, tree := hash("1"), hash("2"), hash("3"), hash("a")
	entry := func(id, parents string) string { return ">" + id + "\t" + tree + "\t" + parents }
	A, B, C := entry(a, ""), entry(b, a), entry(c, b)
	boundary := "-" + A[1:]
	all := revisions{head: c}
	partial := revisions{base: a, head: c}
	for _, tc := range []struct {
		name    string
		refs    revisions
		records []string
	}{
		{"empty full", all, nil},
		{"empty nontrivial range", partial, nil},
		{"missing tree", all, []string{">" + a + "\t"}},
		{"blank record", all, []string{A, "", B, C}},
		{"duplicate", all, []string{A, B, B, C}},
		{"invalid hash", all, []string{A, B, entry(hash("x"), b)}},
		{"null tree", all, []string{A, B, strings.Replace(C, tree, hash("0"), 1)}},
		{"short ID", all, []string{entry("abc", ""), B, C}},
		{"invalid marker", all, []string{"?" + A[1:], B, C}},
		{"unexpected boundary", all, []string{boundary, B, C}},
		{"base scheduled", partial, []string{A, B, C}},
		{"missing base", partial, []string{entry(b, ""), C}},
		{"missing root", all, []string{B, C}},
		{"missing middle", all, []string{A, C}},
		{"missing head", all, []string{A, B}},
		{"missing merge parent", all, []string{A, B, entry(c, b+" "+hash("4"))}},
		{"disconnected", all, []string{A, B, entry(hash("4"), a), C}},
		{"wrong order", all, []string{A, C, B}},
		{"empty parent in list", all, []string{A, B, entry(c, a+"  "+b)}},
		{"self parent", all, []string{A, B, entry(c, c)}},
		{"boundary alone", revisions{base: c, head: c}, []string{"-" + C[1:]}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got, err := tc.refs.plan(strings.Join(tc.records, "\n"))
			if err == nil || len(got) > 0 {
				t.Fatalf("accepted invalid plan: %v, %v", got, err)
			}
		})
	}
	id := strings.Repeat("f", 64)
	list := ">" + id + "\t" + strings.Repeat("e", 64) + "\t"
	tasks, err := (revisions{head: id}).plan(list)
	if err != nil || len(tasks) != 1 || tasks[0].Parent != "" || tasks[0].ID != id {
		t.Fatalf("64-hex root: %v %v", tasks, err)
	}
}

func TestReplayRequiresPinnedHead(t *testing.T) {
	r := newRepo(t)
	r.commit("one")
	err := (repository{r.root, r.env}).replay(revisions{head: "HEAD"}, serial(r.unexpected))
	if err == nil || !strings.Contains(err.Error(), "无效") {
		t.Fatalf("accepted mutable head: %v", err)
	}
}
