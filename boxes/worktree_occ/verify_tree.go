package worktree_occ

import (
	"bufio"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strconv"
	"strings"

	"bbx-go/contracts/primitives/runtimeenv"
)

type verifyEntry struct {
	mode, oid, name string
}

// Pin only the candidate commit, its trees and blobs. Names ending in .gitattributes
// cannot cause filters to change the bytes we subsequently materialize.
func materializeVerifyTree(repo, oid, target string) error {
	if err := CheckTree(repo, oid); err != nil {
		return err
	}
	return installVerifyTree(repo, oid, target)
}

func installVerifyTree(repo, oid, target string) error {
	tree, errTree := Line(repo, "rev-parse", oid+"^{tree}")
	format, errFormat := Line(repo, "rev-parse", "--show-object-format")
	data, errList := Output(repo, "ls-tree", "-r", "-t", "-z", oid)
	if err := errors.Join(errTree, errFormat, errList); err != nil {
		return err
	}
	var entries []verifyEntry
	var objects strings.Builder
	fmt.Fprintln(&objects, oid)
	fmt.Fprintln(&objects, tree)
	for _, row := range nulPaths(data) {
		metadata, name, _ := strings.Cut(row, "\t")
		fields := strings.Fields(metadata)
		entries = append(entries, verifyEntry{fields[0], fields[2], name})
		if fields[1] != "commit" {
			fmt.Fprintln(&objects, fields[2])
		}
	}
	if err := pinVerification(repo, target, oid, format, objects.String()); err != nil {
		return err
	}
	return BlobBatch(target, func(input io.Writer, output *bufio.Reader) error {
		var links []string
		for _, entry := range entries {
			if err := entry.write(target, input, output); err != nil {
				return err
			}
			if entry.mode == "120000" {
				links = append(links, entry.name)
			}
		}
		return verifyLinks(target, links)
	})
}

func pinVerification(repo, target, oid, format, objects string) error {
	if _, err := Git(target, "init", "--quiet", "--template=", "--object-format="+format); err != nil {
		return err
	}
	// Git writes both pack and index directly into the isolated object store.
	pack := filepath.Join(target, ".git", "objects", "pack", "pack")
	if _, err := RunGit(repo, GitOptions{Input: []byte(objects)}, "pack-objects", "-q", pack); err != nil {
		return err
	}
	return pinVerifyIndex(target, oid)
}

func pinVerifyIndex(target, oid string) error {
	if err := os.WriteFile(filepath.Join(target, ".git", "shallow"), []byte(oid+"\n"), 0600); err != nil {
		return err
	}
	if _, err := Git(target, "update-ref", "--no-deref", "HEAD", oid); err != nil {
		return err
	}
	_, err := Git(target, "read-tree", oid)
	return err
}

func verifyLinks(root string, links []string) error {
	for _, name := range links {
		resolved := runtimeenv.ResolvePath(filepath.Join(root, name))
		if resolved != root && !strings.HasPrefix(resolved, root+"/") {
			return fmt.Errorf("Verification symlink escapes the checkout: %s", name)
		}
	}
	return nil
}

func (entry verifyEntry) write(root string, input io.Writer, output *bufio.Reader) error {
	path := filepath.Join(root, entry.name)
	if entry.mode == "160000" || entry.mode == "040000" {
		return os.Mkdir(path, 0755)
	}
	if _, err := fmt.Fprintln(input, entry.oid); err != nil {
		return err
	}
	line, err := output.ReadString('\n')
	fields := strings.Fields(line)
	if err != nil || len(fields) != 3 || fields[0] != entry.oid || fields[1] != "blob" {
		return fmt.Errorf("Missing Git blob for %q", entry.name)
	}
	size, err := strconv.ParseInt(fields[2], 10, 64)
	if err != nil || size < 0 {
		return fmt.Errorf("Invalid Git blob for %q", entry.name)
	}
	data := io.LimitReader(output, size)
	if entry.mode == "120000" {
		target, err := io.ReadAll(data)
		if err != nil || int64(len(target)) != size {
			return fmt.Errorf("Incomplete Git blob for %q", entry.name)
		}
		if err := os.Symlink(string(target), path); err != nil {
			return err
		}
	} else {
		mode := os.FileMode(0644)
		if entry.mode == "100755" {
			mode = 0755
		}
		if err := writeVerifyFile(path, mode, data, size); err != nil {
			return err
		}
	}
	if b, err := output.ReadByte(); err != nil || b != '\n' {
		return fmt.Errorf("Invalid Git blob for %q", entry.name)
	}
	return nil
}

func writeVerifyFile(path string, mode os.FileMode, source io.Reader, size int64) error {
	file, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, mode)
	if err != nil {
		return err
	}
	n, err := io.Copy(file, source)
	if err == nil && n != size {
		err = fmt.Errorf("Incomplete Git blob for %q", path)
	}
	return errors.Join(err, file.Chmod(mode), file.Close())
}

// copyVerifyTree makes a private writable copy with no object hard links.
func copyVerifyTree(root, target string) error {
	return filepath.WalkDir(root, func(path string, entry fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		name := target + strings.TrimPrefix(path, root)
		if entry.IsDir() {
			return os.Mkdir(name, 0700)
		}
		if entry.Type()&os.ModeSymlink != 0 {
			return copyVerifyLink(path, name)
		}
		if !entry.Type().IsRegular() {
			return fmt.Errorf("Unsupported verification entry: %s", path)
		}
		return copyVerifyFile(path, name)
	})
}

func copyVerifyLink(path, name string) error {
	link, err := os.Readlink(path)
	if err != nil {
		return err
	}
	return os.Symlink(link, name)
}

func copyVerifyFile(path, name string) error {
	file, err := os.Open(path)
	if err != nil {
		return err
	}
	info, err := file.Stat()
	if err == nil {
		err = writeVerifyFile(name, info.Mode().Perm(), file, info.Size())
	}
	return errors.Join(err, file.Close())
}
