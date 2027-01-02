package main

import (
	"fmt"
	"os"
)

func main() {
	data, err := os.ReadFile("/value")
	if err != nil || os.Getuid() == 0 {
		os.Exit(2)
	}
	fmt.Print(string(data))
	if _, err := os.Stat("/old"); err == nil {
		fmt.Print("+old")
	} else if !os.IsNotExist(err) {
		os.Exit(3)
	}
}
