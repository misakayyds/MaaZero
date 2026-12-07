package driver

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
)

// Platform-independent mount flags.
const (
	FlagBind     uintptr = 1 << 0
	FlagRec      uintptr = 1 << 1
	FlagSlave    uintptr = 1 << 2
	FlagNoSuid   uintptr = 1 << 3
	FlagNoDev    uintptr = 1 << 4
	FlagNoExec   uintptr = 1 << 5
	FlagReadOnly uintptr = 1 << 6
)

// Platform-independent unmount flags.
const (
	UnmountDetach = 1 << 0
)

// Mounter abstracts Linux filesystem mounting for cross-platform support.
type Mounter interface {
	Mount(source, target, fstype string, flags uintptr, data string) error
	Unmount(target string, flags int) error
	IsMounted(target string) (bool, error)
	ListMountsUnder(prefix string) ([]string, error)
}

// MountEntry describes one mount operation.
type MountEntry struct {
	Name      string
	Source    string
	Target    string
	FSType    string
	Flags     uintptr
	Data      string
	MakeSlave bool
	Optional  bool
}

// buildMountPlan constructs the 16 ordered mount operations.
func buildMountPlan(rootfs, dataRoot, bundleDir string) []MountEntry {
	rootfs = filepath.Clean(rootfs)
	dataRoot = filepath.Clean(dataRoot)
	bundleDir = filepath.Clean(bundleDir)

	return []MountEntry{
		// 1. Pseudo: /proc
		{
			Name:   "proc",
			Source: "proc",
			Target: filepath.Join(rootfs, "proc"),
			FSType: "proc",
			Flags:  FlagNoSuid | FlagNoDev | FlagNoExec,
		},
		// 2. Pseudo: /sys
		{
			Name:      "sys",
			Source:    "/sys",
			Target:    filepath.Join(rootfs, "sys"),
			FSType:    "",
			Flags:     FlagBind | FlagRec,
			MakeSlave: true,
		},
		// 3. Pseudo: /dev
		{
			Name:      "dev",
			Source:    "/dev",
			Target:    filepath.Join(rootfs, "dev"),
			FSType:    "",
			Flags:     FlagBind | FlagRec,
			MakeSlave: true,
		},
		// 4. Pseudo: /dev/pts (newinstance devpts, optional fallback if /dev already has pts)
		{
			Name:     "devpts",
			Source:   "devpts",
			Target:   filepath.Join(rootfs, "dev", "pts"),
			FSType:   "devpts",
			Flags:    FlagNoSuid | FlagNoExec,
			Data:     "newinstance,ptmxmode=0666,mode=620,gid=5",
			Optional: true,
		},
		// 5. Pseudo: /dev/shm
		{
			Name:     "devshm",
			Source:   "tmpfs",
			Target:   filepath.Join(rootfs, "dev", "shm"),
			FSType:   "tmpfs",
			Flags:    FlagNoSuid | FlagNoDev | FlagNoExec,
			Data:     "mode=1777",
			Optional: true,
		},
		// 6. Pseudo: /tmp
		{
			Name:   "tmp",
			Source: "tmpfs",
			Target: filepath.Join(rootfs, "tmp"),
			FSType: "tmpfs",
			Flags:  FlagNoSuid | FlagNoDev,
			Data:   "mode=1777",
		},
		// 7. User vol: config
		{
			Name:   "vol-config",
			Source: filepath.Join(dataRoot, "data", "config"),
			Target: filepath.Join(rootfs, "root", ".config", "maa"),
			FSType: "",
			Flags:  FlagBind,
		},
		// 8. User vol: state
		{
			Name:   "vol-state",
			Source: filepath.Join(dataRoot, "data", "state"),
			Target: filepath.Join(rootfs, "root", ".local", "state", "maa"),
			FSType: "",
			Flags:  FlagBind,
		},
		// 9. User vol: cache
		{
			Name:   "vol-cache",
			Source: filepath.Join(dataRoot, "data", "cache"),
			Target: filepath.Join(rootfs, "root", ".cache", "maa"),
			FSType: "",
			Flags:  FlagBind,
		},
		// 10. User vol: share
		{
			Name:   "vol-share",
			Source: filepath.Join(dataRoot, "data", "share"),
			Target: filepath.Join(rootfs, "root", ".local", "share", "maa"),
			FSType: "",
			Flags:  FlagBind,
		},
		// 11. User vol: logs
		{
			Name:   "vol-logs",
			Source: filepath.Join(dataRoot, "logs"),
			Target: filepath.Join(rootfs, "var", "log", "maa"),
			FSType: "",
			Flags:  FlagBind,
		},
		// 12. Pseudo: /run (for cron pidfiles and transient runtime sockets)
		{
			Name:   "run",
			Source: "tmpfs",
			Target: filepath.Join(rootfs, "run"),
			FSType: "tmpfs",
			Flags:  FlagNoSuid | FlagNoDev,
			Data:   "mode=0755",
		},
		// 13. User vol: local binaries (maa-cli)
		{
			Name:   "vol-bin",
			Source: filepath.Join(dataRoot, "data", "bin"),
			Target: filepath.Join(rootfs, "root", ".local", "bin"),
			FSType: "",
			Flags:  FlagBind,
		},
		// 14. User vol: persistent Android ADB keypair
		{
			Name:   "vol-android",
			Source: filepath.Join(dataRoot, "data", "android"),
			Target: filepath.Join(rootfs, "root", ".android"),
			FSType: "",
			Flags:  FlagBind,
		},
		// 15. User vol: persistent cron spool
		{
			Name:   "vol-crontabs",
			Source: filepath.Join(dataRoot, "data", "crontabs"),
			Target: filepath.Join(rootfs, "var", "spool", "cron", "crontabs"),
			FSType: "",
			Flags:  FlagBind,
		},
		// 16. Project release bundle (immutable release, read-only bind mount)
		{
			Name:   "bundle-project",
			Source: bundleDir,
			Target: filepath.Join(rootfs, "root", "maa-scripts"),
			FSType: "",
			Flags:  FlagBind | FlagReadOnly,
		},
	}
}

// prepareMountDirectories creates required host directories and rootfs mount points.
func prepareMountDirectories(entries []MountEntry) error {
	for _, e := range entries {
		// If it's a bind mount with an existing directory path on host
		if e.Flags&FlagBind != 0 && filepath.IsAbs(e.Source) {
			if err := os.MkdirAll(e.Source, 0700); err != nil {
				return fmt.Errorf("prepare source dir %s: %w", e.Source, err)
			}
		}
		// Target mount point in rootfs
		perm := os.FileMode(0755)
		if e.Name == "tmp" || e.Name == "devshm" {
			perm = 0777
		}
		if err := os.MkdirAll(e.Target, perm); err != nil {
			return fmt.Errorf("prepare target dir %s: %w", e.Target, err)
		}
	}
	return nil
}

// setupDNS writes standard resolv.conf to <rootfs>/etc/resolv.conf.
func setupDNS(rootfs string) error {
	etcDir := filepath.Join(rootfs, "etc")
	if err := os.MkdirAll(etcDir, 0755); err != nil {
		return fmt.Errorf("create rootfs etc dir: %w", err)
	}
	resolvPath := filepath.Join(etcDir, "resolv.conf")
	_ = os.Remove(resolvPath)
	content := "# Generated by maa-managerd\n" +
		"options timeout:1 attempts:1\n" +
		"nameserver 223.5.5.5\n" +
		"nameserver 119.29.29.29\n" +
		"nameserver 1.1.1.1\n"
	return os.WriteFile(resolvPath, []byte(content), 0644)
}

// normalizeRootfsProfile ensures <rootfs>/etc/profile invokes /usr/bin/id via
// an absolute path before PATH is set, avoiding `bash: id: command not found`
// when chroot is entered from Android's /system/bin PATH environment.
func normalizeRootfsProfile(rootfs string) error {
	profilePath := filepath.Join(rootfs, "etc", "profile")
	info, err := os.Lstat(profilePath)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil
		}
		return err
	}
	if !info.Mode().IsRegular() || info.Size() > 64<<10 {
		return nil
	}
	raw, err := os.ReadFile(profilePath)
	if err != nil {
		return err
	}
	updated := strings.ReplaceAll(string(raw), `"$(id -u)"`, `"$(/usr/bin/id -u)"`)
	updated = strings.ReplaceAll(updated, "`id -u`", "`/usr/bin/id -u`")
	if updated == string(raw) {
		return nil
	}
	return os.WriteFile(profilePath, []byte(updated), info.Mode().Perm())
}

const (
	masterySchedulerScriptName = "maa-mastery-scheduler.py"
	masterySchedulerCronName   = "maa-mastery-scheduler"
	masterySchedulerCronBody   = "# Managed by maa-managerd for Fast Mastery V1 scheduler\n" +
		"SHELL=/bin/bash\n" +
		"PATH=/root/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n" +
		"LANG=en_US.UTF-8\n" +
		"PYTHONDONTWRITEBYTECODE=1\n" +
		"MAA_HOME=/root/maa-scripts\n" +
		"MAA_CONFIG_DIR=/root/.config/maa\n" +
		"MAA_DATA_DIR=/root/.local/share/maa\n" +
		"MAA_STATE_DIR=/root/.local/state/maa\n" +
		"MAA_CACHE_DIR=/root/.cache/maa\n" +
		"MAA_LOG_DIR=/var/log/maa\n" +
		"MAA_ADB_ADDR=127.0.0.1:5555\n" +
		"*/5 * * * * root /usr/bin/flock -n -E 0 -o /tmp/maa-mastery-scheduler.lock /usr/bin/env MAA_MASTERY_SCHED_FLOCKED=/tmp/maa-mastery-scheduler.lock /usr/bin/python3 -B /root/maa-scripts/maa-mastery-scheduler.py tick --quiet-noop >> /var/log/maa/mastery-scheduler.log 2>&1\n"
)

// syncMasterySchedulerCron installs or removes <rootfs>/etc/cron.d/maa-mastery-scheduler
// to match whether the active read-only project bundle ships maa-mastery-scheduler.py.
// Using /etc/cron.d keeps the system 5-minute tick isolated from user crontabs and works
// on existing Debian rootfs images without requiring a rootfs rebuild.
func syncMasterySchedulerCron(rootfs, bundleDir string) error {
	etcDir := filepath.Join(rootfs, "etc")
	if info, err := os.Lstat(etcDir); err == nil {
		if info.Mode()&os.ModeSymlink != 0 || !info.IsDir() {
			return fmt.Errorf("rootfs etc path must be a real directory: %s", etcDir)
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return fmt.Errorf("stat rootfs etc dir: %w", err)
	}

	cronDir := filepath.Join(etcDir, "cron.d")
	if info, err := os.Lstat(cronDir); err == nil {
		if info.Mode()&os.ModeSymlink != 0 || !info.IsDir() {
			return fmt.Errorf("rootfs cron.d path must be a real directory: %s", cronDir)
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return fmt.Errorf("stat rootfs cron.d dir: %w", err)
	}

	cronPath := filepath.Join(cronDir, masterySchedulerCronName)
	scriptInfo, err := os.Stat(filepath.Join(bundleDir, masterySchedulerScriptName))
	hasScheduler := err == nil && scriptInfo.Mode().IsRegular()
	if !hasScheduler {
		if err := os.Remove(cronPath); err != nil && !errors.Is(err, os.ErrNotExist) {
			return fmt.Errorf("remove mastery scheduler cron: %w", err)
		}
		return nil
	}

	if err := os.MkdirAll(cronDir, 0755); err != nil {
		return fmt.Errorf("create rootfs cron.d dir: %w", err)
	}
	_ = os.Chmod(cronDir, 0755)

	if existing, err := os.ReadFile(cronPath); err == nil && string(existing) == masterySchedulerCronBody {
		if info, lerr := os.Lstat(cronPath); lerr == nil && info.Mode().IsRegular() {
			_ = os.Chmod(cronPath, 0644)
			return nil
		}
	}

	tmpPath := cronPath + ".maa.tmp"
	_ = os.Remove(tmpPath)
	if err := os.WriteFile(tmpPath, []byte(masterySchedulerCronBody), 0644); err != nil {
		return fmt.Errorf("write mastery scheduler cron temp file: %w", err)
	}
	if err := os.Chmod(tmpPath, 0644); err != nil {
		_ = os.Remove(tmpPath)
		return fmt.Errorf("chmod mastery scheduler cron temp file: %w", err)
	}
	if info, err := os.Lstat(cronPath); err == nil && info.Mode()&os.ModeSymlink != 0 {
		_ = os.Remove(cronPath)
	}
	if err := os.Rename(tmpPath, cronPath); err != nil {
		_ = os.Remove(tmpPath)
		return fmt.Errorf("install mastery scheduler cron: %w", err)
	}
	_ = os.Chmod(cronPath, 0644)
	return nil
}

// unmountLIFO unmounts targets in strict reverse order with MNT_DETACH fallback.
func unmountLIFO(mounter Mounter, stack []string) error {
	var errs []error
	for i := len(stack) - 1; i >= 0; i-- {
		target := stack[i]
		err := mounter.Unmount(target, 0)
		if err != nil {
			// Fallback to lazy detach
			err = mounter.Unmount(target, UnmountDetach)
		}
		if err != nil {
			errs = append(errs, fmt.Errorf("unmount %s: %w", target, err))
		}
	}
	return errors.Join(errs...)
}

// cleanStaleMounts finds any existing mounts under rootfs and unmounts deepest first.
func cleanStaleMounts(mounter Mounter, rootfs string) error {
	mounts, err := mounter.ListMountsUnder(rootfs)
	if err != nil {
		return err
	}
	if len(mounts) == 0 {
		return nil
	}
	// Sort deepest path first
	sort.Slice(mounts, func(i, j int) bool {
		return len(mounts[i]) > len(mounts[j])
	})
	var errs []error
	for _, m := range mounts {
		err := mounter.Unmount(m, 0)
		if err != nil {
			err = mounter.Unmount(m, UnmountDetach)
		}
		if err != nil {
			errs = append(errs, fmt.Errorf("clean mount %s: %w", m, err))
		}
	}
	return errors.Join(errs...)
}
