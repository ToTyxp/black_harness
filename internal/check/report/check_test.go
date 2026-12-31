package report

import (
	"strings"
	"testing"
)

const (
	start = `{"Action":"start","Package":"p"}
`
	testRun = `{"Action":"run","Package":"p","Test":"TestX"}
`
	testPass = `{"Action":"pass","Package":"p","Test":"TestX","Elapsed":0.24}
`
	end = `{"Action":"pass","Package":"p","Elapsed":0.27}
`
	ok     = start + testRun + testPass + end
	cached = start + testRun + testPass + `{"Action":"output","Package":"p","Output":"ok  \tp\t(cached)\n"}
` + end
	buildFailed = `{"Action":"build-output","ImportPath":"p [p.test]","Output":"p.go:6:1: undefined: x\n"}
{"Action":"build-fail","ImportPath":"p [p.test]"}
` + start + `{"Action":"fail","Package":"p","FailedBuild":"p [p.test]"}
`
)

func TestCheckComplete(t *testing.T) {
	parallel := start + testRun + `{"Package":"p","Action":"pause","Test":"TestX"}
{"Package":"p","Action":"cont","Test":"TestX"}
{"Package":"p","Action":"output","Test":"TestX","Output":"ok  \tp\t(cached)\n"}
` + testPass + end
	for _, data := range []string{ok, parallel, strings.TrimSpace(ok)} {
		if err := Check("p", []byte(data)); err != nil {
			t.Fatalf("%s: %v", data, err)
		}
	}
}

func TestCheckRejects(t *testing.T) {
	skip := strings.Replace(testPass, "pass", "skip", 1)
	other := strings.ReplaceAll(ok, `"p"`, `"q"`)
	for _, tc := range []struct{ data, want string }{
		{"", "只允许本包"},
		{"{", "JSON"},
		{other, "只允许本包"},
		{ok + other, "只允许本包"},
		{start + end, "未执行用例"},
		{start + testRun + testPass, "未结束"},
		{start + testRun + end, "最后事件 run"},
		{start + testRun + skip + end, "skip"},
		{start + testRun + strings.Replace(testPass, "pass", "fail", 1) + end, "fail"},
		{strings.Replace(end, "pass", "skip", 1), "无效测试事件"},
		{start + strings.Replace(end, "pass", "skip", 1), "skip"},
		{start + testRun + testPass + strings.Replace(end, "pass", "fail", 1), "fail"},
		{start + testRun + `{"Package":"p","Action":"output","Test":"TestX","Output":"bad.go:8: want 5, got 2\n"}
` + strings.Replace(testPass+end, "pass", "fail", 2), "bad.go:8: want 5, got 2"},
		{cached, "缓存"},
		{buildFailed, "p.go:6:1: undefined: x"},
		{start + `{"Action":"fail","Package":"p","FailedBuild":"lib"}`, "构建失败 lib"},
		{ok + ok, "重复"},
		{ok + end, "无效测试事件"},
		{start + testRun + testRun + testPass + end, "无效测试事件"},
		{start + testPass + end, "无效测试事件"},
		{start + strings.Replace(testRun, "run", "unknown", 1), "无效测试事件"},
		{strings.Replace(ok, "0.24", "-1", 1), "无效测试事件"},
	} {
		err := Check("p", []byte(tc.data))
		if err == nil || !strings.Contains(err.Error(), tc.want) || !strings.Contains(err.Error(), "p") {
			t.Errorf("Check(%q) = %v, want package p and %q", tc.data, err, tc.want)
		}
	}
}
