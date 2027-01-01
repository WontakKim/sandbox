package vm

import (
	"context"
	"crypto/rand"
	"errors"
	"fmt"
	"net"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/Code-Hex/vz/v4"
	"google.golang.org/grpc"

	"sbx/cmd/host/network"
	"sbx/cmd/host/storage"
	"sbx/proto"
	"sbx/proto/guest"
)

const (
	LayersTag     = "layers"
	ImagesTag     = "images"
	RuntimeMemory = 4 << 30
)

// Machine owns the transports. The caller records Identity, then submits
// Configure and subsequent mutations through the Host operation journal.
type Machine struct {
	Client    guest.GuestClient
	Identity  *guest.Identity
	Configure *guest.Configure
	Gateway   *network.Gateway
	mode      guest.Mode
	grants    map[string][]grant
	mu        sync.Mutex
	agents    map[uint32]*vz.VirtioSocketListener

	v          *vz.VirtualMachine
	disk       storage.Disk
	console    *vz.FileHandleSerialPortAttachment
	socket     *vz.VirtioSocketDevice
	conn       *grpc.ClientConn
	lifetime   context.Context
	finish     context.CancelCauseFunc
	stopNotify func()
	closeOnce  sync.Once
	closeErr   error
}

// Start verifies the Guest without issuing any mutations. ctx controls startup
// only. The caller keeps exclusive ownership of the disk until detachment.
func Start(ctx context.Context, c Config) (*Machine, error) {
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if err := c.validate(); err != nil {
		return nil, err
	}
	if err := CheckDetached(c.Disk); err != nil {
		return nil, err
	}
	// VIRTIO_BLK_ID_BYTES bounds the serial that the Guest reads from sysfs.
	disk := &guest.Disk{Id: rand.Text()[:20], SizeBytes: uint64(c.Disk.Size), Kind: c.Kind}
	m := &Machine{mode: c.Mode, disk: c.Disk, Configure: &guest.Configure{Disk: disk}}
	if err := m.boot(ctx, c); err != nil {
		if errors.Is(err, errPending) {
			return nil, err
		}
		return nil, errors.Join(fmt.Errorf("start %s machine: %w", c.Mode, err), m.Close())
	}
	return m, nil
}

// VZ start has no cancellation API. If our caller abandons a start, keep
// ownership through its completion and stop before allowing disk recovery.
func (m *Machine) startNative(ctx context.Context, start func() error) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	attaching.Store(m.disk.ID, true)
	done := make(chan error, 1)
	go func() { done <- start() }()
	select {
	case err := <-done:
		attaching.Delete(m.disk.ID)
		return err
	case <-ctx.Done():
		go func() {
			<-done
			if m.Close() == nil {
				attaching.Delete(m.disk.ID)
			}
		}()
		return errors.Join(ctx.Err(), errPending)
	}
}

func (m *Machine) boot(ctx context.Context, c Config) error {
	kernel, root, err := c.system()
	if err != nil {
		return err
	}
	args := "console=hvc0 quiet panic=0 init=/sbin/init ro rootfstype=ext4 root=/dev/vda sbx.mode=" + strings.ToLower(c.Mode.String()) + " sbx.run=" + c.RunID
	loader, err := vz.NewLinuxBootLoader(kernel, vz.WithCommandLine(args))
	if err != nil {
		return err
	}
	memory := uint64(RuntimeMemory)
	if c.Mode == guest.Mode_PREPARATION {
		memory = 1 << 30
	}
	cfg, err := vz.NewVirtualMachineConfiguration(loader, 2, memory)
	if err != nil {
		return err
	}
	if err := m.devices(cfg, root, c.Console); err != nil {
		return err
	}
	if c.Mode == guest.Mode_PREPARATION {
		if err := checkLayers(c.Layers); err != nil {
			return err
		}
		layers, err := readOnlyShare(LayersTag, c.Layers)
		if err != nil {
			return err
		}
		cfg.SetDirectorySharingDevicesVirtualMachineConfiguration([]vz.DirectorySharingDeviceConfiguration{layers})
	} else {
		if c.Mode == guest.Mode_RUNTIME {
			if err := m.runtimeShares(cfg, *c.Workspace); err != nil {
				return err
			}
			m.Gateway, err = network.Open(*c.Policy)
		} else {
			m.Gateway, err = network.OpenBuilder()
		}
		if err != nil {
			return err
		}
		if err := m.attachNetwork(cfg); err != nil {
			return err
		}
		if c.Mode == guest.Mode_RUNTIME {
			for _, port := range c.Policy.Forward {
				m.Configure.Network.Forward = append(m.Configure.Network.Forward, uint32(port))
			}
		}
	}
	ok, err := cfg.Validate()
	if err != nil {
		return err
	}
	if !ok {
		return errors.New("invalid machine configuration")
	}
	m.v, err = vz.NewVirtualMachine(cfg)
	if err != nil {
		return err
	}
	if err := m.disk.Check(); err != nil {
		return err
	}
	var disconnected chan *vz.DisconnectedError
	if m.Gateway != nil {
		disconnected = make(chan *vz.DisconnectedError, 1)
		stop, err := m.v.NetworkDeviceAttachmentWasDisconnectedNotify(disconnected)
		if err != nil {
			return err
		}
		m.stopNotify = stop
	}
	if err := m.startNative(ctx, func() error { return m.v.Start() }); err != nil {
		return err
	}
	if err := m.disk.Check(); err != nil {
		return err
	}
	devices := m.v.SocketDevices()
	if len(devices) != 1 {
		return errors.New("expected one control socket device")
	}
	m.socket = devices[0]
	transport, err := m.connect(ctx)
	if err != nil {
		return err
	}
	if err := m.verify(ctx, transport, c.RunID); err != nil {
		return err
	}
	m.watchGuest()
	if m.Gateway != nil {
		go func() {
			select {
			case <-m.Done():
			case <-disconnected:
				m.finish(errors.New("virtual network disconnected"))
			case <-m.Gateway.Done():
				m.finish(errors.Join(errors.New("network gateway stopped"), m.Gateway.Err()))
			}
		}()
	}
	return nil
}

func (m *Machine) verify(ctx context.Context, transport net.Conn, run string) error {
	conn, err := rpc.NewClient(onceTransport(transport))
	if err != nil {
		transport.Close()
		return err
	}
	client := guest.NewGuestClient(conn)
	id, err := guest.Verify(ctx, client, m.mode, run, "")
	if err != nil {
		conn.Close()
		transport.Close()
		return err
	}
	m.Client, m.conn, m.Identity = client, conn, id
	m.lifetime, m.finish = context.WithCancelCause(context.Background())
	return nil
}

// Done signals a lost machine, Guest or transport, or an explicit Close.
func (m *Machine) Done() <-chan struct{} { return m.lifetime.Done() }
func (m *Machine) Err() error {
	if err := context.Cause(m.lifetime); err != context.Canceled {
		return err
	}
	return nil
}

func (m *Machine) watchGuest() {
	run, boot := m.Identity.RunId, m.Identity.BootId
	go func() {
		tick := time.NewTicker(time.Second)
		defer tick.Stop()
		for {
			select {
			case <-m.Done():
				return
			case <-tick.C:
			}
			ctx, cancel := context.WithTimeout(m.lifetime, 10*time.Second)
			_, err := guest.Verify(ctx, m.Client, m.mode, run, boot)
			cancel()
			if err != nil {
				m.finish(fmt.Errorf("lost verified Guest: %w", err))
				return
			}
		}
	}()
}

func (m *Machine) attachNetwork(cfg *vz.VirtualMachineConfiguration) error {
	attachment, err := vz.NewFileHandleNetworkDeviceAttachment(m.Gateway.Attachment())
	if err != nil {
		return err
	}
	device, err := vz.NewVirtioNetworkDeviceConfiguration(attachment)
	if err != nil {
		return err
	}
	mac, err := net.ParseMAC(network.GuestMAC)
	if err != nil {
		return err
	}
	address, err := vz.NewMACAddress(mac)
	if err != nil {
		return err
	}
	device.SetMACAddress(address)
	cfg.SetNetworkDevicesVirtualMachineConfiguration([]*vz.VirtioNetworkDeviceConfiguration{device})
	m.Configure.Network = &guest.Network{AddressCidr: fmt.Sprintf("%s/%d", network.GuestIP, network.PrefixBits), Gateway: network.GatewayIP, Dns: network.GatewayIP}
	return nil
}

// ListenSSH reserves a dedicated port for one approved agent for this boot.
// Close the listener on revocation; do not redirect a port to a new agent.
func (m *Machine) ListenSSH(port uint32) (net.Listener, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.mode != guest.Mode_RUNTIME || m.lifetime.Err() != nil || port < 1024 || port == 7100 || port == 7101 || port == ^uint32(0) || m.agents[port] != nil {
		return nil, errors.New("expected a dedicated runtime SSH port")
	}
	l, err := m.socket.Listen(port)
	if err != nil {
		return nil, err
	}
	if m.agents == nil {
		m.agents = make(map[uint32]*vz.VirtioSocketListener)
	}
	m.agents[port] = l
	return l, nil
}

func (m *Machine) DialBuildKit(ctx context.Context) (net.Conn, error) {
	if m.mode != guest.Mode_BUILDER || m.v.State() != vz.VirtualMachineStateRunning {
		return nil, errors.New("BuildKit requires a running builder")
	}
	return m.socket.ConnectContext(ctx, 7101)
}

// gRPC can redial even when RPC retries are disabled. A fresh transport
// would not be covered by the original Guest handshake.
func onceTransport(conn net.Conn) func(context.Context) (net.Conn, error) {
	var used atomic.Bool
	return func(context.Context) (net.Conn, error) {
		if used.Swap(true) {
			return nil, net.ErrClosed
		}
		return conn, nil
	}
}

func (m *Machine) connect(ctx context.Context) (net.Conn, error) {
	// The port opens after Linux initialization. Retry only the transport
	// connection, never a Guest RPC or a machine start.
	for m.v.State() == vz.VirtualMachineStateRunning {
		conn, err := m.socket.ConnectContext(ctx, 7100)
		if err == nil {
			return conn, nil
		}
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(20 * time.Millisecond):
		}
	}
	return nil, errors.New("machine stopped before Guest connection")
}

func block(path string, readOnly bool) (*vz.VirtioBlockDeviceConfiguration, error) {
	attachment, err := vz.NewDiskImageStorageDeviceAttachment(path, readOnly)
	if err != nil {
		return nil, err
	}
	return vz.NewVirtioBlockDeviceConfiguration(attachment)
}

func (m *Machine) devices(cfg *vz.VirtualMachineConfiguration, root string, console *os.File) error {
	system, err := block(root, true)
	if err != nil {
		return err
	}
	work, err := block(m.disk.Path, false)
	if err != nil {
		return err
	}
	if err := work.SetBlockDeviceIdentifier(m.Configure.Disk.Id); err != nil {
		return err
	}
	cfg.SetStorageDevicesVirtualMachineConfiguration([]vz.StorageDeviceConfiguration{system, work})
	entropy, err := vz.NewVirtioEntropyDeviceConfiguration()
	if err != nil {
		return err
	}
	cfg.SetEntropyDevicesVirtualMachineConfiguration([]*vz.VirtioEntropyDeviceConfiguration{entropy})
	socket, err := vz.NewVirtioSocketDeviceConfiguration()
	if err != nil {
		return err
	}
	cfg.SetSocketDevicesVirtualMachineConfiguration([]vz.SocketDeviceConfiguration{socket})
	m.console, err = vz.NewFileHandleSerialPortAttachment(nil, console)
	if err != nil {
		return err
	}
	port, err := vz.NewVirtioConsoleDeviceSerialPortConfiguration(m.console)
	if err != nil {
		return err
	}
	cfg.SetSerialPortsVirtualMachineConfiguration([]*vz.VirtioConsoleDeviceSerialPortConfiguration{port})
	return nil
}

func readOnlyShare(tag, path string) (*vz.VirtioFileSystemDeviceConfiguration, error) {
	d, err := vz.NewSharedDirectory(path, true)
	if err != nil {
		return nil, err
	}
	share, err := vz.NewSingleDirectoryShare(d)
	if err != nil {
		return nil, err
	}
	dev, err := vz.NewVirtioFileSystemDeviceConfiguration(tag)
	if err != nil {
		return nil, err
	}
	dev.SetDirectoryShare(share)
	return dev, nil
}

// Close force-stops the machine. Normally stop workloads and acknowledge Guest
// Shutdown first. A failed stop is not authority to discard the disk.
func (m *Machine) Close() error {
	m.closeOnce.Do(func() {
		if m.finish != nil {
			m.finish(nil)
		}
		if m.stopNotify != nil {
			m.stopNotify()
		}
		m.mu.Lock()
		defer m.mu.Unlock()
		if m.conn != nil {
			m.closeErr = m.conn.Close()
		}
		for _, l := range m.agents {
			m.closeErr = errors.Join(m.closeErr, l.Close())
		}
		if m.v != nil && m.v.State() != vz.VirtualMachineStateStopped {
			m.closeErr = errors.Join(m.closeErr, m.v.Stop())
			if m.v.State() != vz.VirtualMachineStateStopped {
				m.closeErr = errors.Join(m.closeErr, errors.New("machine stop not confirmed"))
				return
			}
		}
		if m.Gateway != nil {
			m.closeErr = errors.Join(m.closeErr, m.Gateway.Close())
		}
		if m.console != nil {
			m.closeErr = errors.Join(m.closeErr, m.console.Close())
		}
		m.closeErr = errors.Join(m.closeErr, checkIdle(m.disk))
	})
	return m.closeErr
}
