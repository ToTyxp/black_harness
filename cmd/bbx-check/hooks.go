package main

import (
	"fmt"
	"os"
	"path/filepath"

	"bbx-go/internal/check/hooks"
	"bbx-go/internal/check/receipt"
)

func (w workspace) install(binary string, err error) error {
	if err != nil {
		return err
	}
	// Git alone needs to see the user's hooksPath configuration.
	env := []string{"PATH=" + os.Getenv("PATH"), "HOME=" + os.Getenv("HOME")}
	for _, name := range []string{"XDG_CONFIG_HOME", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"} {
		if val, ok := os.LookupEnv(name); ok {
			env = append(env, name+"="+val)
		}
	}
	return hooks.Install(w.root, env, binary)
}

func (w workspace) dispatch(args []string) error {
	switch filepath.Base(args[0]) {
	case "pre-commit":
		return w.checkIndex("", true)
	case "commit-msg":
		if len(args) != 2 {
			return fmt.Errorf("commit-msg 需要标题文件")
		}
		return receipt.Message(args[1])
	case "post-commit":
		return receipt.Verify(w.root, w.env)
	}
	return w.command(args[1:])
}
