package worktree_occ

import (
	"bufio"
	"bytes"
	"context"
	"fmt"
	"io"
	"os/exec"
	"strings"

	"bbx-go/vocab"
)

type AdvanceOptions struct {
	Verify                      [][2]string
	Recovering, RequireCheckout bool
	Record                      func() error
}

type refRequest func(command, response string) error

func preparedTransaction(repo, ref, commands string, use func(refRequest) error) error {
	cmd := gitProcess(context.Background(), repo, nil, "update-ref", "--no-deref", "--stdin")
	return refTransaction(cmd, ref, commands, use)
}

// Closing stdin without commit tells Git to abort the prepared transaction.
// Wait before reading stderr: os/exec may be copying it concurrently.
func refTransaction(cmd *exec.Cmd, ref, commands string, use func(refRequest) error) (err error) {
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	in, err := cmd.StdinPipe()
	if err != nil {
		return gitIOError(err)
	}
	out, err := cmd.StdoutPipe()
	if err != nil {
		in.Close()
		return gitIOError(err)
	}
	if err := cmd.Start(); err != nil {
		return gitIOError(err)
	}
	failed := vocab.NewError("land", "BRANCH_CAS_FAILED", ref)
	defer func() {
		in.Close()
		wait := cmd.Wait()
		if err == failed || err == nil && wait != nil {
			err = vocab.NewError("land", "BRANCH_CAS_FAILED", ref+": "+strings.TrimSpace(stderr.String()))
		}
	}()
	lines := bufio.NewScanner(out)
	request := func(command, response string) error {
		if _, err := io.WriteString(in, command); err != nil || !lines.Scan() || strings.TrimSpace(lines.Text()) != response {
			return failed
		}
		return nil
	}
	if err := request("start\n", "start: ok"); err != nil {
		return err
	}
	if err := request(commands+"prepare\n", "prepare: ok"); err != nil {
		return err
	}
	return use(request)
}

// RestoreCheckout only reverses the exact unpublished checkout under a verified ref.
func RestoreCheckout(repo, checkout, ref, tip, prepared string) error {
	return preparedTransaction(repo, ref, fmt.Sprintf("verify %s %s\n", ref, tip), func(request refRequest) error {
		need, err := NeedsCheckoutUpdate(checkout, ref, tip, prepared, true)
		if err != nil {
			return err
		}
		if !need && tip != prepared {
			if _, err := Git(checkout, "read-tree", "-m", "-u", prepared, tip); err != nil {
				return err
			}
		}
		return request("abort\n", "abort: ok")
	})
}

func Advance(repo, ref, old, new string, opts AdvanceOptions) error {
	current, err := RefOID(repo, ref)
	if err != nil {
		return err
	}
	if current != old {
		return vocab.NewError("land", "BRANCH_CAS_FAILED", ref)
	}
	ok, err := Ancestor(repo, old, new)
	if err != nil {
		return err
	}
	if !ok {
		return vocab.NewError("land", "NON_FAST_FORWARD", ref)
	}
	checkout, err := CheckoutForUpdate(repo, ref, opts.RequireCheckout)
	if err != nil {
		return err
	}
	var commands strings.Builder
	fmt.Fprintf(&commands, "update %s %s %s\n", ref, new, old)
	for _, v := range opts.Verify {
		fmt.Fprintf(&commands, "verify %s %s\n", v[0], v[1])
	}
	return preparedTransaction(repo, ref, commands.String(), func(request refRequest) error {
		return publishCheckout(repo, checkout, ref, old, new, opts, request)
	})
}

func publishCheckout(repo, checkout, ref, old, new string, opts AdvanceOptions, request refRequest) error {
	need := false
	if checkout != "" {
		var err error
		need, err = NeedsCheckoutUpdate(checkout, ref, old, new, opts.Recovering)
		if err != nil {
			return err
		}
	}
	if opts.Record != nil {
		if err := opts.Record(); err != nil {
			return err
		}
	}
	if need {
		if _, err := Git(checkout, "read-tree", "-m", "-u", old, new); err != nil {
			return err
		}
	}
	err := request("commit\n", "commit: ok")
	if err != nil && checkout != "" && old != new {
		current, check := RefOID(repo, ref)
		if check != nil {
			return check
		}
		if current == old {
			if _, undo := Git(checkout, "read-tree", "-m", "-u", new, old); undo != nil {
				return undo
			}
		}
	}
	return err
}
