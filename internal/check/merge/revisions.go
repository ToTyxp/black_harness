package merge

import (
	"fmt"
	"strings"
)

// Require full Git object IDs in the repository's hash format. The all-zero
// value denotes a missing object, not a commit or tree.
func validObjectID(id string, width int) bool {
	return (width == 40 || width == 64) && len(id) == width &&
		strings.Trim(id, "0123456789abcdef") == "" && strings.Trim(id, "0") != ""
}

func (revs revisions) acceptsMarker(marker byte, id string) bool {
	return marker == '>' && id != revs.base || marker == '-' && revs.base != "" && id != revs.head
}

// Every listed commit except HEAD must be the parent of a later commit.
// In a nonempty range the accepted base must appear on the boundary.
func (revs revisions) complete(seen, tips map[string]bool) bool {
	return len(tips) == 1 && tips[revs.head] && (revs.base == "" || seen[revs.base])
}

// Git marks commits in the range with '>' and excluded parents with '-'.
// A merge can point across the boundary to an ancestor earlier than base.
// Verify all parent edges, but schedule only the commits inside the range.
func (revs revisions) plan(list string) ([]Revision, error) {
	if list == "" && revs.base != "" && revs.head == revs.base {
		return nil, nil
	}
	var tasks []Revision
	seen, tips := map[string]bool{}, map[string]bool{}
	for line := range strings.SplitSeq(list, "\n") {
		fields := strings.Split(line, "\t")
		if len(fields) != 3 || len(fields[0]) < 2 {
			return nil, fmt.Errorf("无效的历史记录: %q", line)
		}
		marker, id, tree := fields[0][0], fields[0][1:], fields[1]
		if !validObjectID(id, len(revs.head)) || !validObjectID(tree, len(revs.head)) || seen[id] {
			return nil, fmt.Errorf("无效或重复的历史对象: %q", line)
		}
		if !revs.acceptsMarker(marker, id) {
			return nil, fmt.Errorf("无效的历史边界: %q", line)
		}
		boundary := marker == '-'
		task := Revision{ID: id, Tree: tree, Head: revs.head}
		if fields[2] != "" {
			for parent := range strings.SplitSeq(fields[2], " ") {
				if !validObjectID(parent, len(revs.head)) || !boundary && !seen[parent] {
					return nil, fmt.Errorf("提交 %s 的父提交无效、缺失或顺序错误: %q", id, parent)
				}
				if !boundary {
					delete(tips, parent)
					if task.Parent == "" {
						task.Parent = parent
					}
				}
			}
		}
		seen[id], tips[id] = true, true
		if !boundary {
			tasks = append(tasks, task)
		}
	}
	if !revs.complete(seen, tips) {
		return nil, fmt.Errorf("历史范围不完整: %s..%s", revs.base, revs.head)
	}
	return tasks, nil
}
