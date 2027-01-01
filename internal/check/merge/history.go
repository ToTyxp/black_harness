package merge

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"sync"
)

// Revision identifies one immutable commit. Parent is the first parent, or
// empty for a root. Head is the same frozen candidate for every visit.
type Revision struct {
	ID, Tree, Parent, Head string
}

// History runs at most Workers visits at a time. Visit must be concurrency
// safe and finish writing its receipt before returning. A successful visit
// must produce a receipt. Output is used only by the ordered publisher.
type History struct {
	Workers int
	Output  io.Writer
	Visit   func(Revision, io.Writer) error
}

type receipt struct {
	id   string
	data []byte
	err  error
}

func (h History) run(tasks []Revision) error {
	jobs := make(chan int, len(tasks))
	for i := range tasks {
		jobs <- i
	}
	close(jobs)
	results := make([]receipt, len(tasks))
	var workers sync.WaitGroup
	for range min(h.Workers, len(tasks)) {
		workers.Go(func() {
			for i := range jobs {
				task := tasks[i]
				var out bytes.Buffer
				err := h.Visit(task, &out)
				results[i] = receipt{id: task.ID, data: out.Bytes(), err: err}
			}
		})
	}
	workers.Wait()
	var failures []error
	for i, task := range tasks {
		if err := results[i].publish(task.ID, h.Output); err != nil {
			failures = append(failures, fmt.Errorf("提交 %s 复验失败: %w", task.ID, err))
		}
	}
	return errors.Join(failures...)
}

func (r receipt) publish(id string, output io.Writer) error {
	if r.id != id {
		return fmt.Errorf("历史回执缺失或顺序错误，收到 %q", r.id)
	}
	if len(r.data) == 0 {
		if r.err == nil {
			return errors.New("缺少历史复验输出")
		}
		return r.err
	}
	n, err := output.Write(r.data)
	if err == nil && n != len(r.data) {
		err = io.ErrShortWrite
	}
	if err != nil {
		return errors.Join(r.err, fmt.Errorf("写入历史回执: %w", err))
	}
	return r.err
}
