package workspace

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"net"
	"slices"
	"sync"
	"time"

	"github.com/opencontainers/go-digest"
	"google.golang.org/protobuf/proto"

	"sbx/cmd/host/config"
	"sbx/cmd/host/guest"
	"sbx/cmd/host/share"
	"sbx/cmd/host/state"
	"sbx/cmd/host/vm"
	"sbx/proto"
	wire "sbx/proto/guest"
)

type containers struct {
	owner     *state.Owner
	client    *guest.Client
	identity  *wire.Identity
	peer      wire.GuestClient
	share     func(state.Record, string, bool) (string, string, error)
	listenSSH func(uint32) (net.Listener, error)
	setup     chan struct{} // Serialize setup, never hold up releases on a pending handshake.
	mu        sync.Mutex
	nextPort  uint32
	shared    map[containerKey]*container
}

type containerKey struct {
	manifest                           digest.Digest
	restricted, noConfig, trustHostCAs bool
	ca, grants                         [sha256.Size]byte
}

type container struct {
	plan   *config.Plan
	id     string
	users  int
	cancel context.CancelFunc
	files  *share.Files
	proxy  *agentProxy
	lost   <-chan struct{}
}

func (active *container) watchGrants() {
	active.lost = active.files.Done
	if active.proxy == nil {
		return
	}
	if active.files.Done == nil {
		active.lost = active.proxy.done
		return
	}
	lost := make(chan struct{})
	active.lost = lost
	go func() {
		select {
		case <-active.files.Done:
		case <-active.proxy.done:
		}
		close(lost)
	}()
}

func (active *container) close() error {
	active.cancel()
	if active.proxy != nil {
		active.proxy.Close()
	}
	return active.files.Close()
}

func newContainers(owner *state.Owner, client *guest.Client, m *vm.Machine) *containers {
	return &containers{
		owner: owner, client: client, identity: m.Identity, peer: m.Client,
		setup: make(chan struct{}, 1),
		share: m.Share, listenSSH: m.ListenSSH, shared: make(map[containerKey]*container),
		nextPort: 7102, // 7100 and 7101 are reserved for Guest control and BuildKit.
	}
}

type containerLease struct {
	id      string
	lost    <-chan struct{}
	retire  func() // Withdraw from reuse on uncertain health, without disturbing other commands.
	release func() error
}

func checkContainerAccess(ctx context.Context, r *request, access *config.Access, lost <-chan struct{}) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if err := r.checkWorkspace(); err != nil {
		return err
	}
	if err := access.Recheck(); err != nil {
		return err
	}
	select {
	case <-lost:
		return errors.New("container access was interrupted")
	default:
		return ctx.Err()
	}
}

// Reserve both routes for the whole boot, even when joining an existing Container.
func (c *containers) reserve(ctx context.Context, access *config.Access) ([]byte, error) {
	approved := access.Mounts
	if access.Agent != nil {
		approved = append(slices.Clone(approved), config.Grant{Kind: "ssh-socket", Source: *access.Agent})
	}
	var mounts []state.Mount
	for _, grant := range approved {
		m := state.Mount{Path: grant.Source.Path, Writable: grant.Writable, Additional: grant.Kind == "share"}
		mounts = append(mounts, m)
		if grant.Source.Literal != m.Path {
			m.Path = grant.Source.Literal
			mounts = append(mounts, m)
		}
	}
	if err := c.owner.AddMounts(ctx, mounts...); err != nil {
		return nil, err
	}
	if err := access.Recheck(); err != nil {
		return nil, err
	}
	return json.Marshal(approved)
}

// acquire needs the paired approved request, access and public CA bundle for
// an already mounted image. The caller fences consent and owns one release
// after the command ends or if final admission fails.
func (c *containers) acquire(ctx context.Context, r *request, access *config.Access, manifest digest.Digest, caPEM []byte) (*containerLease, error) {
	select {
	case c.setup <- struct{}{}:
		defer func() { <-c.setup }()
	case <-ctx.Done():
		return nil, ctx.Err()
	}
	record := c.owner.Record()
	if c.identity.GetMode() != wire.Mode_RUNTIME || record.RunID != c.identity.RunId ||
		record.BootID == "" || record.BootID != c.identity.BootId ||
		r.workspace != record.Workspace || r.launch == nil || access == nil {
		return nil, errors.New("expected an approved launch for this workspace boot")
	}
	if manifest.Validate() != nil || manifest.Algorithm() != digest.SHA256 {
		return nil, errors.New("invalid image manifest digest")
	}
	if err := checkContainerAccess(ctx, r, access, nil); err != nil {
		return nil, err
	}
	if !r.plan.TrustHostCAs && len(caPEM) != 0 {
		return nil, errors.New("host certificates were not approved")
	}
	grants, err := c.reserve(ctx, access)
	if err != nil {
		return nil, err
	}
	key := containerKey{
		manifest: manifest, restricted: r.plan.Restricted, noConfig: r.launch.NoConfig,
		trustHostCAs: r.plan.TrustHostCAs, ca: sha256.Sum256(caPEM), grants: sha256.Sum256(grants),
	}
	if !r.launch.Isolated {
		if lease := c.join(key, r.plan); lease != nil {
			present, err := c.present(ctx, lease.id)
			if err == nil && !present {
				lease.retire()
				err = errors.New("active container missing from Guest inventory")
			}
			if err == nil {
				err = checkContainerAccess(ctx, r, access, lease.lost)
			}
			if err != nil {
				return nil, errors.Join(err, lease.release())
			}
			return lease, nil
		}
	}
	active, err := c.create(ctx, r, access, manifest, caPEM)
	if err != nil {
		return nil, err
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if !r.launch.Isolated {
		c.shared[key] = active
	}
	return c.lease(key, active), nil
}

func (c *containers) create(ctx context.Context, r *request, access *config.Access, manifest digest.Digest, caPEM []byte) (_ *container, err error) {
	record := c.owner.Record()
	tag, path, err := c.share(record, r.workspace.Path, true)
	if err != nil {
		return nil, err
	}
	create := &wire.CreateContainer{
		ContainerId: rand.Text(), User: "sandbox", ManifestDigest: string(manifest), HostCaPem: caPEM,
		Mounts: []*wire.Mount{{Kind: wire.Mount_PROJECT, Target: "/workspace", Writable: true, Tag: tag, RelativePath: path}},
	}
	for _, grant := range access.Mounts {
		if !grant.Source.Directory {
			continue
		}
		if err := access.Recheck(); err != nil {
			return nil, err
		}
		tag, path, err := c.share(record, grant.Source.Path, grant.Writable)
		if err != nil {
			return nil, err
		}
		create.Mounts = append(create.Mounts, &wire.Mount{Kind: wire.Mount_DIRECTORY, Target: grant.Target, Writable: grant.Writable, Tag: tag, RelativePath: path})
	}
	lifetime, revoke := context.WithCancel(context.Background())
	detach := context.AfterFunc(ctx, revoke)
	files, err := share.Open(lifetime, c.peer, c.identity, create.ContainerId, access)
	detach()
	if err != nil {
		revoke()
		return nil, errors.Join(ctx.Err(), err)
	}
	create.Mounts = append(create.Mounts, files.Mounts...)
	active := &container{id: create.ContainerId, plan: r.plan, files: files, cancel: revoke}
	defer func() {
		if err != nil {
			err = errors.Join(err, active.close())
		}
	}()
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if access.Agent != nil {
		if c.nextPort == ^uint32(0) {
			return nil, errors.New("no unused SSH agent ports remain")
		}
		create.AgentPort = c.nextPort
		c.nextPort++
		listener, err := c.listenSSH(create.AgentPort)
		if err != nil {
			return nil, err
		}
		active.proxy, err = startAgent(lifetime, listener, access)
		if err != nil {
			return nil, err
		}
	}
	active.watchGrants()
	if err := checkContainerAccess(ctx, r, access, active.lost); err != nil {
		return nil, err
	}
	ctx, cancel := context.WithTimeout(ctx, time.Minute)
	defer cancel()
	mutation := &wire.Mutation{Action: &wire.Mutation_CreateContainer{CreateContainer: create}}
	// Apply adds a 32-hex-digit operation ID, the same length as the run ID.
	envelope := &wire.Mutation{Operation: &wire.Operation{RunId: record.RunID, BootId: record.BootID, Id: record.RunID}}
	if proto.Size(mutation)+proto.Size(envelope) > rpc.MaxMessageBytes {
		return nil, errors.New("container settings exceed the Guest message limit")
	}
	if err := c.client.Apply(ctx, mutation); err != nil {
		// Even a canceled or unacknowledged create may have taken effect.
		present, checkErr := c.present(context.Background(), active.id)
		if present {
			checkErr = c.stop(active.id)
		}
		return nil, errors.Join(err, checkErr)
	}
	if err := checkContainerAccess(ctx, r, access, active.lost); err != nil {
		return nil, errors.Join(err, c.stop(active.id))
	}
	return active, nil
}

func (c *containers) join(key containerKey, plan *config.Plan) *containerLease {
	c.mu.Lock()
	defer c.mu.Unlock()
	active := c.shared[key]
	if active == nil || !active.plan.SameTrust(plan) {
		return nil
	}
	select {
	case <-active.lost:
		return nil
	default:
		return c.lease(key, active)
	}
}

func (c *containers) lease(key containerKey, active *container) *containerLease {
	active.users++
	remove := func() {
		if c.shared[key] == active {
			delete(c.shared, key)
		}
	}
	retire := func() { c.mu.Lock(); defer c.mu.Unlock(); remove() }
	return &containerLease{id: active.id, lost: active.lost, retire: retire, release: sync.OnceValue(func() error {
		c.mu.Lock()
		active.users--
		last := active.users == 0
		if last {
			remove()
		}
		c.mu.Unlock()
		if !last {
			return nil
		}
		return errors.Join(c.stop(active.id), active.close())
	})}
}

func (c *containers) present(ctx context.Context, id string) (bool, error) {
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	inventory, err := c.client.Inventory(ctx)
	if err != nil {
		return false, err
	}
	return slices.Contains(inventory.ContainerIds, id), nil
}

func (c *containers) stop(id string) error {
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	stop := &wire.StopContainer{ContainerId: id}
	return c.client.Apply(ctx, &wire.Mutation{Action: &wire.Mutation_StopContainer{StopContainer: stop}})
}
