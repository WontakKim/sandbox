package rpc_test

import (
	"testing"

	"google.golang.org/protobuf/proto"

	"sbx/proto"
)

func TestTerminalFrames(t *testing.T) {
	for _, test := range []struct {
		frame *rpc.Input
		valid bool
	}{
		{&rpc.Input{}, false},
		{&rpc.Input{Data: &rpc.Input_Stdin{Stdin: []byte{0}}}, true},
		{&rpc.Input{Data: &rpc.Input_Eof{Eof: &rpc.Empty{}}}, true},
		{&rpc.Input{Data: &rpc.Input_Signal{Signal: 0}}, false},
		{&rpc.Input{Data: &rpc.Input_Signal{Signal: 15}}, true},
		{&rpc.Input{Data: &rpc.Input_Resize{Resize: &rpc.Window{Rows: 40, Columns: 80}}}, true},
		{&rpc.Input{Data: &rpc.Input_Resize{Resize: &rpc.Window{Rows: 0, Columns: 80}}}, false},
		{&rpc.Input{Data: &rpc.Input_Resize{Resize: &rpc.Window{Rows: 40, Columns: 1 << 16}}}, false},
	} {
		if test.frame.IsValid() != test.valid {
			t.Errorf("input %v: want valid=%t", test.frame, test.valid)
		}
	}
	for _, test := range []struct {
		exit  *rpc.Exit
		valid bool
	}{
		{&rpc.Exit{}, false},
		{&rpc.Exit{Status: &rpc.Exit_Code{Code: 0}}, true},
		{&rpc.Exit{Status: &rpc.Exit_Code{Code: 137}}, true},
		{&rpc.Exit{Status: &rpc.Exit_Code{Code: 256}}, false},
		{&rpc.Exit{Status: &rpc.Exit_Signal{Signal: 9}}, true},
		{&rpc.Exit{Status: &rpc.Exit_Signal{Signal: 0}}, false},
		{&rpc.Exit{Status: &rpc.Exit_Failure{Failure: "start failed"}}, true},
		{&rpc.Exit{Status: &rpc.Exit_Failure{}}, false},
	} {
		data, err := proto.Marshal(test.exit)
		if err != nil {
			t.Fatal(err)
		}
		got := &rpc.Exit{}
		if err := proto.Unmarshal(data, got); err != nil || !proto.Equal(got, test.exit) || got.IsValid() != test.valid {
			t.Errorf("exit %v: got %v, %v; want valid=%t", test.exit, got, err, test.valid)
		}
	}
}
