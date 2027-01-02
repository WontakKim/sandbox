package rpc

import "math"

// Linux ARM64 numbers signals from 1 through SIGRTMAX.
func isSignal(number uint32) bool { return number > 0 && number <= 64 }

func (w *Window) IsValid() bool {
	return w.GetRows() > 0 && w.Rows <= math.MaxUint16 && w.Columns > 0 && w.Columns <= math.MaxUint16
}

func (in *Input) IsValid() bool {
	switch frame := in.GetData().(type) {
	case *Input_Stdin:
		return true
	case *Input_Eof:
		return frame.Eof != nil
	case *Input_Signal:
		return isSignal(frame.Signal)
	case *Input_Resize:
		return frame.Resize.IsValid()
	default:
		return false
	}
}

func (e *Exit) IsValid() bool {
	switch result := e.GetStatus().(type) {
	case *Exit_Code:
		return result.Code <= math.MaxUint8
	case *Exit_Signal:
		return isSignal(result.Signal)
	case *Exit_Failure:
		return result.Failure != ""
	default:
		return false
	}
}
