package host

import "golang.org/x/sys/unix"

func peerCredentials(fd int) (uint32, int64, error) {
	cred, err := unix.GetsockoptUcred(fd, unix.SOL_SOCKET, unix.SO_PEERCRED)
	if err != nil {
		return 0, 0, err
	}
	return cred.Uid, int64(cred.Pid), nil
}
