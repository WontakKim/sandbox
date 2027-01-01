// Package guest records Host operations on a verified Guest connection.
package guest

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"regexp"
	"time"
	"unicode/utf8"

	"google.golang.org/protobuf/proto"

	"sbx/cmd/host/state"
	"sbx/proto"
	wire "sbx/proto/guest"
)

type Client struct {
	store    *state.Store
	peer     wire.GuestClient
	identity *wire.Identity
}

var (
	ErrNoSpace = errors.New("Guest reported insufficient disk space")
	ErrAck     = errors.New("Guest result recorded but acknowledgement not confirmed")
	runID      = regexp.MustCompile(`^[a-f0-9]{32}$`)
	// Match the Guest's container and process identifier grammar.
	guestID = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$`)
)

// New borrows the connection verified by sbx/proto/guest.Verify for this boot.
func New(store *state.Store, peer wire.GuestClient, identity *wire.Identity) (*Client, error) {
	if store == nil || peer == nil || identity.GetVersion() != rpc.Version || !runID.MatchString(identity.RunId) ||
		identity.BootId == "" || len(identity.BootId) > 128 || !utf8.ValidString(identity.BootId) {
		return nil, errors.New("a state store and verified Guest connection are required")
	}
	switch identity.Mode {
	case wire.Mode_RUNTIME, wire.Mode_BUILDER, wire.Mode_PREPARATION:
		return &Client{store, peer, proto.CloneOf(identity)}, nil
	default:
		return nil, errors.New("invalid Guest mode")
	}
}

func (c *Client) begin(ctx context.Context) (*wire.Operation, error) {
	var id [16]byte
	rand.Read(id[:])
	op := &wire.Operation{RunId: c.identity.RunId, BootId: c.identity.BootId, Id: hex.EncodeToString(id[:])}
	return op, c.store.Begin(ctx, op.RunId, op.Id)
}

func (c *Client) allows(m *wire.Mutation) bool {
	mode := c.identity.Mode
	switch {
	case m.GetConfigure() != nil:
		n := m.GetConfigure().Network
		return mode == wire.Mode_RUNTIME || n == nil || mode == wire.Mode_BUILDER && len(n.Forward) == 0
	case m.GetPrepare() != nil:
		return mode == wire.Mode_PREPARATION
	case m.GetMountImage() != nil:
		return mode == wire.Mode_RUNTIME
	case m.GetCreateContainer() != nil:
		return mode == wire.Mode_RUNTIME && guestID.MatchString(m.GetCreateContainer().ContainerId)
	case m.GetStopContainer() != nil:
		return mode == wire.Mode_RUNTIME && guestID.MatchString(m.GetStopContainer().ContainerId)
	case m.GetStopProcess() != nil:
		return mode == wire.Mode_RUNTIME && guestID.MatchString(m.GetStopProcess().ProcessId)
	default:
		return m.GetShutdown() != nil
	}
}

// Apply assigns an operation ID. An error does not mean the request had no
// effect: state.ErrUnknown, ErrAck and cancellation must not trigger replay.
func (c *Client) Apply(ctx context.Context, request *wire.Mutation) error {
	if request.GetOperation() != nil || !c.allows(request) {
		return errors.New("invalid mutation for this Guest")
	}
	op, err := c.begin(ctx)
	if err != nil {
		return err
	}
	m := proto.CloneOf(request)
	m.Operation = op
	result, err := c.peer.Apply(ctx, m)
	if err != nil {
		result = nil
	}
	_, err = c.finish(ctx, op, result, false)
	return errors.Join(ctx.Err(), err)
}

// Only the read-only lookup can be repeated.
func (c *Client) resolve(ctx context.Context, op *wire.Operation, result *wire.Result) (*wire.Result, error) {
	for {
		if result == nil {
			var err error
			result, err = c.peer.GetOperation(ctx, op)
			if err != nil {
				return nil, state.ErrUnknown
			}
		}
		if !proto.Equal(result.GetOperation(), op) {
			return nil, state.ErrUnknown
		}
		if result.GetPending() == nil {
			return result, nil
		}
		select {
		case <-ctx.Done():
			return nil, state.ErrUnknown
		case <-time.After(50 * time.Millisecond):
			result = nil
		}
	}
}

// A disconnected caller still needs a bounded attempt to resolve and record the operation.
func (c *Client) finish(parent context.Context, op *wire.Operation, reply *wire.Result, executing bool) (*rpc.Exit, error) {
	ctx, cancel := context.WithTimeout(context.WithoutCancel(parent), 2*time.Second)
	defer cancel()
	result, err := c.resolve(ctx, op, reply)
	if err != nil {
		return nil, err
	}

	// Rebuild outcomes rather than trusting Guest text or opaque protobuf fields.
	var saved wire.Result
	exit := result.GetExit()
	switch {
	case !executing && result.GetDone() != nil:
		saved.Outcome = &wire.Result_Done{Done: &rpc.Empty{}}
	case executing && exit.IsValid() && exit.GetFailure() == "":
		saved.Outcome = &wire.Result_Exit{Exit: &rpc.Exit{Status: exit.Status}}
	case result.GetFailure() != nil || executing && exit.GetFailure() != "":
		noSpace := result.GetFailure().GetNoSpace()
		saved.Outcome = &wire.Result_Failure{Failure: &wire.Failure{NoSpace: noSpace}}
		err = errors.New("Guest operation failed")
		if noSpace {
			err = ErrNoSpace
		}
	default:
		return nil, state.ErrUnknown
	}
	return saved.GetExit(), errors.Join(err, c.complete(ctx, op, &saved))
}

func (c *Client) complete(ctx context.Context, op *wire.Operation, result *wire.Result) error {
	data, err := proto.Marshal(result)
	if err != nil {
		return err
	}
	return c.store.Complete(ctx, op.RunId, op.Id, data, func() error {
		if _, err := c.peer.Acknowledge(ctx, op); err != nil {
			return ErrAck
		}
		return nil
	})
}
