package runtime

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"encoding/json"
	"io"
	"os"
	"path"
	"path/filepath"
	"sort"
	"strings"
	"testing"
	"time"
)

type projectAllowlistDoc struct {
	Schema int      `json:"schema"`
	Files  []string `json:"files"`
}

func loadProjectAllowlist(t *testing.T) []string {
	t.Helper()
	allowlistPath := filepath.Join("..", "..", "..", "packaging", "project", "project-files.json")
	raw, err := os.ReadFile(allowlistPath)
	if err != nil {
		t.Fatalf("ReadFile(%s): %v", allowlistPath, err)
	}
	var doc projectAllowlistDoc
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatalf("Unmarshal(%s): %v", allowlistPath, err)
	}
	if doc.Schema != 1 || len(doc.Files) == 0 {
		t.Fatalf("invalid project-files.json: schema=%d count=%d", doc.Schema, len(doc.Files))
	}
	files := append([]string(nil), doc.Files...)
	sort.Strings(files)
	return files
}

func buildCleanCheckoutProjectTarball(t *testing.T) (string, []string) {
	t.Helper()
	sourceDir := filepath.Join("..", "..", "..", "packaging", "project", "source")
	names := loadProjectAllowlist(t)

	outPath := filepath.Join(t.TempDir(), "maa-phone-project-test.tar.gz")
	outFile, err := os.Create(outPath)
	if err != nil {
		t.Fatalf("Create temp tarball: %v", err)
	}
	defer outFile.Close()

	mtime := time.Unix(978307200, 0).UTC()
	gzw := gzip.NewWriter(outFile)
	gzw.ModTime = mtime
	tw := tar.NewWriter(gzw)

	for _, name := range names {
		raw, err := os.ReadFile(filepath.Join(sourceDir, filepath.FromSlash(name)))
		if err != nil {
			t.Fatalf("ReadFile(%s): %v", name, err)
		}
		if name == "maa-webui.py" {
			raw = bytes.Replace(raw, []byte(`server = WEB_SERVER_CLASS(("0.0.0.0", PORT), Handler)`), []byte(`server = WEB_SERVER_CLASS(("127.0.0.1", PORT), Handler)`), 1)
			raw = bytes.Replace(raw, []byte("PORT = 8088"), []byte("PORT = 8089"), 1)
			raw = bytes.Replace(raw, []byte("http://0.0.0.0:{PORT}"), []byte("http://127.0.0.1:{PORT}"), 1)
		}
		mode := int64(0o644)
		if strings.HasSuffix(strings.ToLower(name), ".sh") {
			mode = 0o755
		}
		hdr := &tar.Header{
			Typeflag: tar.TypeReg,
			Name:     name,
			Size:     int64(len(raw)),
			Mode:     mode,
			ModTime:  mtime,
			Uid:      0,
			Gid:      0,
			Uname:    "root",
			Gname:    "root",
			Format:   tar.FormatGNU,
		}
		if err := tw.WriteHeader(hdr); err != nil {
			t.Fatalf("WriteHeader(%s): %v", name, err)
		}
		if _, err := tw.Write(raw); err != nil {
			t.Fatalf("Write(%s): %v", name, err)
		}
	}
	if err := tw.Close(); err != nil {
		t.Fatalf("tar Close: %v", err)
	}
	if err := gzw.Close(); err != nil {
		t.Fatalf("gzip Close: %v", err)
	}
	return outPath, names
}

func TestProjectTarballFlawlessAndAdversarialMutations(t *testing.T) {
	tarballPath, allowlist := buildCleanCheckoutProjectTarball(t)
	sourceDir := filepath.Join("..", "..", "..", "packaging", "project", "source")

	f, err := os.Open(tarballPath)
	if err != nil {
		t.Fatalf("Open project tarball: %v", err)
	}
	defer f.Close()

	gzr, err := gzip.NewReader(f)
	if err != nil {
		t.Fatalf("New gzip reader: %v", err)
	}
	defer gzr.Close()

	tr := tar.NewReader(gzr)
	tempDir := t.TempDir()

	memberCount := 0
	const expectedMtime = int64(978307200)

	for {
		header, err := tr.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			t.Fatalf("Tar read next: %v", err)
		}

		memberCount++

		// 1. Invariant: regular files only; flat or single-level allowlisted asset dir (fonts/*.woff2)
		if header.Typeflag != tar.TypeReg {
			t.Errorf("Member %q has non-regular typeflag %d", header.Name, header.Typeflag)
		}
		if strings.Contains(header.Name, "\\") {
			t.Errorf("Member %q contains backslash path separator", header.Name)
		}
		ext := strings.ToLower(path.Ext(header.Name))
		if strings.Contains(header.Name, "/") {
			parts := strings.Split(header.Name, "/")
			if len(parts) != 2 {
				t.Errorf("Member %q exceeds allowed 1-level asset depth", header.Name)
			} else if allowedExts, ok := allowedProjectAssetDirs[parts[0]]; !ok || !allowedExts[ext] {
				t.Errorf("Member %q is not in an allowlisted asset directory", header.Name)
			}
		} else if !allowedProjectExtensions[ext] {
			t.Errorf("Member %q has non-allowlisted extension %q", header.Name, ext)
		}

		// 2. Invariant: deterministic mtime (978307200)
		if header.ModTime.Unix() != expectedMtime {
			t.Errorf("Member %q has mtime %d, want %d", header.Name, header.ModTime.Unix(), expectedMtime)
		}

		// 3. Invariant: root ownership (uid=0, gid=0, uname="root", gname="root")
		if header.Uid != 0 || header.Gid != 0 || header.Uname != "root" || header.Gname != "root" {
			t.Errorf("Member %q has non-root ownership: uid=%d gid=%d uname=%q gname=%q",
				header.Name, header.Uid, header.Gid, header.Uname, header.Gname)
		}

		// Extract to tempDir
		destPath := filepath.Join(tempDir, filepath.FromSlash(header.Name))
		if err := os.MkdirAll(filepath.Dir(destPath), 0o755); err != nil {
			t.Fatalf("MkdirAll(%s): %v", filepath.Dir(destPath), err)
		}
		outFile, err := os.OpenFile(destPath, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, os.FileMode(header.Mode))
		if err != nil {
			t.Fatalf("Create extracted file %s: %v", destPath, err)
		}
		if _, err := io.Copy(outFile, tr); err != nil {
			outFile.Close()
			t.Fatalf("Extract file %s: %v", destPath, err)
		}
		outFile.Close()

		// 4. Invariant: binary .woff2 fonts must survive archive round-trip byte-for-byte
		if ext == ".woff2" {
			gotBytes, err := os.ReadFile(destPath)
			if err != nil {
				t.Fatalf("ReadFile(%s): %v", destPath, err)
			}
			wantBytes, err := os.ReadFile(filepath.Join(sourceDir, filepath.FromSlash(header.Name)))
			if err != nil {
				t.Fatalf("ReadFile source(%s): %v", header.Name, err)
			}
			if !bytes.Equal(gotBytes, wantBytes) {
				t.Fatalf("Binary asset %s mutated during archive round-trip", header.Name)
			}
		}
	}

	if memberCount != len(allowlist) {
		t.Fatalf("Tarball member count = %d, want %d", memberCount, len(allowlist))
	}

	// Step 1: ScanProjectDir on clean unpacked archive must pass with 100% acceptance
	if err := ScanProjectDir(tempDir); err != nil {
		t.Fatalf("ScanProjectDir on unpacked clean tarball failed: %v", err)
	}

	// Step 2: Adversarial Mutations - confirm ScanProjectDir strictly rejects them
	t.Run("Mutation_AddDirectory", func(t *testing.T) {
		subDir := filepath.Join(tempDir, "adversarial_subfolder")
		if err := os.Mkdir(subDir, 0755); err != nil {
			t.Fatal(err)
		}
		defer os.RemoveAll(subDir)

		err := ScanProjectDir(tempDir)
		if err == nil || !strings.Contains(err.Error(), "must be flat") {
			t.Fatalf("ScanProjectDir on directory added: err=%v, want 'must be flat'", err)
		}
	})

	t.Run("Mutation_BadFileInFonts", func(t *testing.T) {
		badFile := filepath.Join(tempDir, "fonts", "evil.sh")
		if err := os.WriteFile(badFile, []byte("#!/bin/sh\n"), 0644); err != nil {
			t.Fatal(err)
		}
		defer os.Remove(badFile)

		err := ScanProjectDir(tempDir)
		if err == nil || !strings.Contains(err.Error(), "not an allowlisted asset file") {
			t.Fatalf("ScanProjectDir on non-woff2 in fonts/: err=%v", err)
		}
	})

	t.Run("Mutation_NestedDirInFonts", func(t *testing.T) {
		nestedDir := filepath.Join(tempDir, "fonts", "nested")
		if err := os.Mkdir(nestedDir, 0755); err != nil {
			t.Fatal(err)
		}
		defer os.RemoveAll(nestedDir)

		err := ScanProjectDir(tempDir)
		if err == nil || !strings.Contains(err.Error(), "must be single-level") {
			t.Fatalf("ScanProjectDir on nested dir in fonts/: err=%v", err)
		}
	})

	t.Run("Mutation_CorruptWoff2Header", func(t *testing.T) {
		badFont := filepath.Join(tempDir, "fonts", "bad.woff2")
		if err := os.WriteFile(badFont, []byte("BAD_HEADER_BYTES"), 0644); err != nil {
			t.Fatal(err)
		}
		defer os.Remove(badFont)

		err := ScanProjectDir(tempDir)
		if err == nil || !strings.Contains(err.Error(), "invalid woff2 header") {
			t.Fatalf("ScanProjectDir on invalid woff2 header: err=%v", err)
		}
	})

	t.Run("Mutation_CRByteInCss", func(t *testing.T) {
		target := filepath.Join(tempDir, "maa-webui.css")
		orig, err := os.ReadFile(target)
		if err != nil {
			t.Fatal(err)
		}
		corrupted := append([]byte("/* cr */\r\n"), orig...)
		if err := os.WriteFile(target, corrupted, 0644); err != nil {
			t.Fatal(err)
		}
		defer os.WriteFile(target, orig, 0644)

		err = ScanProjectDir(tempDir)
		if err == nil || !strings.Contains(err.Error(), "contains CR bytes") {
			t.Fatalf("ScanProjectDir on CSS CR byte corruption: err=%v, want 'contains CR bytes'", err)
		}
	})

	t.Run("Mutation_NonAllowlistedExtensionExe", func(t *testing.T) {
		badFile := filepath.Join(tempDir, "exploit.exe")
		if err := os.WriteFile(badFile, []byte("binary payload\n"), 0755); err != nil {
			t.Fatal(err)
		}
		defer os.Remove(badFile)

		err := ScanProjectDir(tempDir)
		if err == nil || !strings.Contains(err.Error(), "not an allowlisted project file") {
			t.Fatalf("ScanProjectDir on .exe file: err=%v, want 'not an allowlisted project file'", err)
		}
	})

	t.Run("Mutation_NonAllowlistedExtensionMarkdown", func(t *testing.T) {
		badFile := filepath.Join(tempDir, "README.md")
		if err := os.WriteFile(badFile, []byte("# Docs\n"), 0644); err != nil {
			t.Fatal(err)
		}
		defer os.Remove(badFile)

		err := ScanProjectDir(tempDir)
		if err == nil || !strings.Contains(err.Error(), "not an allowlisted project file") {
			t.Fatalf("ScanProjectDir on .md file: err=%v, want 'not an allowlisted project file'", err)
		}
	})

	t.Run("Mutation_MissingRequiredMaaRun", func(t *testing.T) {
		target := filepath.Join(tempDir, "maa-run.sh")
		bakDir := t.TempDir()
		bak := filepath.Join(bakDir, "maa-run.sh")
		if err := os.Rename(target, bak); err != nil {
			t.Fatal(err)
		}
		defer os.Rename(bak, target)

		err := ScanProjectDir(tempDir)
		if err == nil || !strings.Contains(err.Error(), "missing maa-run.sh") {
			t.Fatalf("ScanProjectDir without maa-run.sh: err=%v, want 'missing maa-run.sh'", err)
		}
	})

	t.Run("Mutation_MissingRequiredAutoUpdate", func(t *testing.T) {
		target := filepath.Join(tempDir, "maa-auto-update.sh")
		bakDir := t.TempDir()
		bak := filepath.Join(bakDir, "maa-auto-update.sh")
		if err := os.Rename(target, bak); err != nil {
			t.Fatal(err)
		}
		defer os.Rename(bak, target)

		err := ScanProjectDir(tempDir)
		if err == nil || !strings.Contains(err.Error(), "missing maa-auto-update.sh") {
			t.Fatalf("ScanProjectDir without maa-auto-update.sh: err=%v, want 'missing maa-auto-update.sh'", err)
		}
	})

	t.Run("Mutation_MissingRequiredWebUI", func(t *testing.T) {
		target := filepath.Join(tempDir, "maa-webui.py")
		bakDir := t.TempDir()
		bak := filepath.Join(bakDir, "maa-webui.py")
		if err := os.Rename(target, bak); err != nil {
			t.Fatal(err)
		}
		defer os.Rename(bak, target)

		err := ScanProjectDir(tempDir)
		if err == nil || !strings.Contains(err.Error(), "missing maa-webui.py") {
			t.Fatalf("ScanProjectDir without maa-webui.py: err=%v, want 'missing maa-webui.py'", err)
		}
	})

	t.Run("Mutation_ForbiddenDeviceHelper", func(t *testing.T) {
		badFile := filepath.Join(tempDir, "ssh_watchdog.sh")
		if err := os.WriteFile(badFile, []byte("#!/bin/sh\nexit 0\n"), 0755); err != nil {
			t.Fatal(err)
		}
		defer os.Remove(badFile)

		err := ScanProjectDir(tempDir)
		if err == nil || !strings.Contains(err.Error(), "must not be part of a distributed project") {
			t.Fatalf("ScanProjectDir on forbidden device helper: err=%v, want 'must not be part of a distributed project'", err)
		}
	})

	t.Run("Mutation_ForbiddenCredential", func(t *testing.T) {
		badFile := filepath.Join(tempDir, "tg.txt")
		if err := os.WriteFile(badFile, []byte("123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11\n"), 0600); err != nil {
			t.Fatal(err)
		}
		defer os.Remove(badFile)

		err := ScanProjectDir(tempDir)
		if err == nil || !strings.Contains(err.Error(), "must not be part of a distributed project") {
			t.Fatalf("ScanProjectDir on forbidden credential: err=%v, want 'must not be part of a distributed project'", err)
		}
	})

	t.Run("Mutation_CRByteInScript", func(t *testing.T) {
		target := filepath.Join(tempDir, "maa-run.sh")
		orig, err := os.ReadFile(target)
		if err != nil {
			t.Fatal(err)
		}
		corrupted := append([]byte("\r\n"), orig...)
		if err := os.WriteFile(target, corrupted, 0755); err != nil {
			t.Fatal(err)
		}
		defer os.WriteFile(target, orig, 0755)

		err = ScanProjectDir(tempDir)
		if err == nil || !strings.Contains(err.Error(), "contains CR bytes") {
			t.Fatalf("ScanProjectDir on CR byte corruption: err=%v, want 'contains CR bytes'", err)
		}
	})

	t.Run("Mutation_EmptyAllowlistedFile", func(t *testing.T) {
		badFile := filepath.Join(tempDir, "empty.py")
		if err := os.WriteFile(badFile, []byte(""), 0644); err != nil {
			t.Fatal(err)
		}
		defer os.Remove(badFile)

		err := ScanProjectDir(tempDir)
		if err == nil || !strings.Contains(err.Error(), "is empty") {
			t.Fatalf("ScanProjectDir on empty file: err=%v, want 'is empty'", err)
		}
	})
}
