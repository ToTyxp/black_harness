package pysource

import (
	"encoding/binary"
	"testing"
)

func TestCodePageScalars(t *testing.T) {
	for _, c := range []struct {
		charset string
		code    byte
		decoded string
	}{
		{"windows-1252", 0x80, "€"},
		{"CP1251", 0xc0, "А"},
		{"iso_8859_15", 0xa4, "€"},
		{"koi8-r", 0xc0, "ю"},
		{"macintosh", 0x80, "Ä"},
	} {
		start := "# coding: " + c.charset + "\nx='"
		got, err := decodeSource(append([]byte(start), c.code, '\''))
		if err != nil || got != start+c.decoded+"'" {
			t.Errorf("%s: %q %v", c.charset, got, err)
		}
	}
}

func TestUTF16Pairs(t *testing.T) {
	got, err := decodeWide([]byte{0xd8, 0x3d, 0xde, 0x03}, binary.BigEndian)
	if err != nil || got != "😃" {
		t.Fatalf("UTF-16 pair: %q %v", got, err)
	}
	if _, err := decodeWide([]byte{0xd8, 0x3d}, binary.BigEndian); err == nil {
		t.Fatal("truncated pair accepted")
	}
}
