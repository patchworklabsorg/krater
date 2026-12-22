package main

import (
	"encoding/binary"
	"errors"
	"fmt"
	"os"
	"strings"
)

// sifRoot finds the number of a SIF file's root file system. Apptainer needs it to mount one folder of the image apart
// from the image itself. The file is the job's, so nothing in it is taken on trust.
func sifRoot(path string) (int, error) {
	f, err := os.Open(path)
	if err != nil {
		return 0, err
	}
	defer f.Close()
	var header struct {
		Launch                                   [32]byte
		Magic                                    [10]byte
		Version, Arch                            [3]byte
		ID                                       [16]byte
		Created, Modified                        int64
		Free, Total, Offset, Size, Data, DataLen int64
	}
	if err := binary.Read(f, binary.LittleEndian, &header); err != nil || !strings.HasPrefix(string(header.Magic[:]), "SIF_MAGIC") {
		return 0, errors.New("the image isn't a SIF file")
	}
	if header.Total < 1 || header.Total > 4096 || header.Offset < 1 {
		return 0, errors.New("the SIF file's list of parts can't be read")
	}
	if _, err := f.Seek(header.Offset, 0); err != nil {
		return 0, err
	}
	const (
		partition     = 0x4004
		squashfs      = 1
		primarySystem = 2
	)
	for range header.Total {
		var part struct {
			Type                                    int32
			Used                                    bool
			ID, Group, Link                         uint32
			Offset, Size, Padded, Created, Modified int64
			UID, GID                                int64
			Name                                    [128]byte
			FileSystem, Kind                        int32
			Rest                                    [376]byte
		}
		if err := binary.Read(f, binary.LittleEndian, &part); err != nil {
			return 0, errors.New("the SIF file's list of parts can't be read")
		}
		if part.Used && part.Type == partition && part.Kind == primarySystem {
			if part.FileSystem != squashfs {
				return 0, fmt.Errorf("the image's file system is of a kind that isn't supported (%d): build it without encryption", part.FileSystem)
			}
			return int(part.ID), nil
		}
	}
	return 0, errors.New("the SIF file has no root file system")
}
