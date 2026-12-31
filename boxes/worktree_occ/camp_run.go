package worktree_occ

import (
	"sync"

	"bbx-go/contracts/ports/worktree"
)

// runCampJobs drains all submitted work, retaining the first error in
// completion order. A failed ticket never cancels a sibling.
func runCampJobs(jobs []campJob, execute func(campJob) error) error {
	queue := make(chan campJob, len(jobs))
	for _, job := range jobs {
		queue <- job
	}
	close(queue)
	var workers sync.WaitGroup
	var first error
	var record sync.Once
	for range min(len(jobs), worktree.F3MaxParallelSlots) {
		workers.Go(func() {
			for job := range queue {
				if err := execute(job); err != nil {
					record.Do(func() { first = err })
				}
			}
		})
	}
	workers.Wait()
	return first
}

func (e *WorktreeOccEngine) RunCamp(repo string, receipt worktree.SubmitResult) error {
	repo, s, err := e.repository(repo)
	if err != nil {
		return err
	}
	run, items, err := campTransaction(s, receipt, campAction{start: true})
	if err != nil {
		return err
	}
	jobs := make([]campJob, len(items))
	for i, item := range items {
		jobs[i], err = freezeJob(repo, s, run, item)
		if err != nil {
			return err
		}
	}
	return runCampJobs(jobs, func(job campJob) error {
		_, err := job.execute(e.Rounds.Run, e.Rounds.workerEvents)
		return err
	})
}
