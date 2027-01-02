package terminal

import (
	"fmt"
	"os"
	"strings"
	"sync/atomic"
	"time"
)

// Progress takes escaped labels and cumulative phase boundaries from the Host.
// Only the transient line interpolates elapsed time between updates.
type Progress struct {
	Out     *os.File
	rows    []stage
	elapsed time.Duration
	started time.Time
	detail  atomic.Pointer[spinnerDetail]
	stop    func()
}

type spinnerDetail struct {
	text    string
	elapsed time.Duration
}

type stage struct {
	label, duration string
}

func (p *Progress) Elapsed() time.Duration {
	if detail := p.detail.Load(); detail != nil {
		return detail.elapsed
	}
	return p.elapsed
}

func (p *Progress) Step(label string, elapsed time.Duration) {
	p.Note(label, elapsed)
	p.started = time.Now()
	p.resume()
}

// Note records an observed result that has no measured interval of its own.
func (p *Progress) Note(label string, elapsed time.Duration) {
	p.End(elapsed)
	p.rows = append(p.rows, stage{label: label})
	if !canAnimate(p.Out) {
		fmt.Fprintln(p.Out, label)
	}
}

// Detail updates the active spinner without starting a new timed stage.
func (p *Progress) Detail(label, text string, elapsed time.Duration) bool {
	if p.started.IsZero() || p.rows[len(p.rows)-1].label != label {
		return false
	}
	p.detail.Store(&spinnerDetail{text: text, elapsed: elapsed})
	return true
}

func (p *Progress) End(elapsed time.Duration) {
	p.Pause()
	p.detail.Store(nil)
	if !p.started.IsZero() {
		p.rows[len(p.rows)-1].duration = seconds(elapsed - p.elapsed)
		p.started = time.Time{}
	}
	p.elapsed = elapsed
}

func seconds(d time.Duration) string { return fmt.Sprintf("%.1fs", d.Seconds()) }

func (p *Progress) line(label, duration string) string {
	// Leave the last cell empty to avoid wrapping into the next line.
	columns := min(72, Columns(p.Out)-1)
	space := columns - Width(duration)
	if duration == "" || space < 5 {
		return Fit(label, columns)
	}
	label = Fit(label, space-1)
	return label + strings.Repeat(" ", space-Width(label)) + duration
}

func (p *Progress) Notice(message string) {
	p.Pause()
	Notice(p.Out, message)
	p.resume()
}

func (p *Progress) resume() {
	if p.started.IsZero() || p.stop != nil || !canAnimate(p.Out) {
		return
	}
	frames := []rune("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏")
	label := p.rows[len(p.rows)-1].label
	draw := func(index int) error {
		title := string(frames[index]) + " " + label
		if detail := p.detail.Load(); detail != nil {
			title += " · " + detail.text
		}
		line := p.line(title, seconds(p.elapsed+time.Since(p.started)))
		_, err := p.Out.WriteString("\r\x1b[2K" + line)
		return err
	}
	if draw(0) != nil {
		return
	}
	stop, done := make(chan struct{}), make(chan struct{})
	go func() {
		defer close(done)
		ticker := time.NewTicker(250 * time.Millisecond)
		defer ticker.Stop()
		for i := 1; ; i = (i + 1) % len(frames) {
			select {
			case <-stop:
				return
			case <-ticker.C:
				if draw(i) != nil {
					return
				}
			}
		}
	}()
	p.stop = func() {
		close(stop)
		<-done
		p.Out.WriteString("\r\x1b[2K")
	}
}

// Pause joins the refresh loop before another writer takes the terminal.
func (p *Progress) Pause() {
	if p.stop != nil {
		p.stop()
		p.stop = nil
	}
}

func (p *Progress) Finish(title string, success bool) {
	if len(p.rows) == 0 {
		return
	}
	active := !p.started.IsZero()
	if active {
		p.End(p.elapsed + time.Since(p.started))
	}
	if !canAnimate(p.Out) {
		fmt.Fprintf(p.Out, "%s (%s)\n", title, seconds(p.elapsed))
	} else {
		if !success && !active {
			title = "✘ " + title
		}
		fmt.Fprintln(p.Out, Style(p.Out, "1", p.line("[+] "+title, seconds(p.elapsed))))
		for i, row := range p.rows {
			mark := " ✔ "
			if !success && active && i == len(p.rows)-1 {
				mark = " ✘ "
			}
			fmt.Fprintln(p.Out, p.line(mark+row.label, row.duration))
		}
	}
	*p = Progress{Out: p.Out}
}
