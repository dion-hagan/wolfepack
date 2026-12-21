package procutil

import (
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"io/fs"
	"path/filepath"
	"sort"
	"strings"
	"testing"
)

// allowedUnflaggedGoExecFuncs lists the strictly interactive or GUI-only
// functions where Windows console-hiding is intentionally omitted:
//   - den/proc_windows.go:openAppBrowser launches GUI Edge/Chrome windows
//     (its cmd.exe fallback in the same function still calls procutil.HideWindow).
//   - setupcmd/setup.go:defaultInteractiveRunner attaches stdin/stdout/stderr
//     directly to the user's interactive terminal during `howl setup`.
var allowedUnflaggedGoExecFuncs = map[string]bool{
	"den/proc_windows.go:openAppBrowser":         true,
	"setupcmd/setup.go:defaultInteractiveRunner": true,
}

func isExecCommandCall(call *ast.CallExpr) bool {
	sel, ok := call.Fun.(*ast.SelectorExpr)
	if !ok {
		return false
	}
	id, ok := sel.X.(*ast.Ident)
	if !ok || id.Name != "exec" {
		return false
	}
	return sel.Sel.Name == "Command" || sel.Sel.Name == "CommandContext"
}

func isNonWindowsOSCheck(cond ast.Expr) bool {
	bin, ok := cond.(*ast.BinaryExpr)
	if !ok {
		return false
	}
	sel, ok := bin.X.(*ast.SelectorExpr)
	if !ok {
		return false
	}
	id, ok := sel.X.(*ast.Ident)
	if !ok || id.Name != "runtime" || sel.Sel.Name != "GOOS" {
		return false
	}
	lit, ok := bin.Y.(*ast.BasicLit)
	if !ok || lit.Kind != token.STRING {
		return false
	}
	val := strings.Trim(lit.Value, `"`)
	if bin.Op == token.EQL {
		return val == "darwin" || val == "linux"
	}
	if bin.Op == token.NEQ {
		return val == "windows"
	}
	return false
}

func isHideWindowCall(call *ast.CallExpr) (string, bool) {
	if len(call.Args) != 1 {
		return "", false
	}
	argID, ok := call.Args[0].(*ast.Ident)
	if !ok {
		return "", false
	}
	switch fn := call.Fun.(type) {
	case *ast.SelectorExpr:
		if id, ok := fn.X.(*ast.Ident); ok && id.Name == "procutil" && fn.Sel.Name == "HideWindow" {
			return argID.Name, true
		}
	case *ast.Ident:
		if fn.Name == "detachCmd" {
			return argID.Name, true
		}
	}
	return "", false
}

func isCmdExecMethodCall(call *ast.CallExpr) (string, bool) {
	sel, ok := call.Fun.(*ast.SelectorExpr)
	if !ok {
		return "", false
	}
	id, ok := sel.X.(*ast.Ident)
	if !ok {
		return "", false
	}
	switch sel.Sel.Name {
	case "Run", "Start", "Output", "CombinedOutput":
		return id.Name, true
	}
	return "", false
}

type cmdBinding struct {
	varName string
	pos     token.Pos
	line    int
	// branchID is non-zero when the binding occurs inside an if/else branch so
	// mutually-exclusive assignments to the same cmd variable (e.g.
	// `if ... { cmd = exec.Command(...) } else { cmd = exec.Command(...) };
	// procutil.HideWindow(cmd)`) are recognized as one control-flow path.
	branchIfPos token.Pos
}

// auditGoFileAST checks one parsed Go file for:
//  1. Forbidden DETACHED_PROCESS references (outside procutil/hide_windows.go).
//  2. Every Windows-reachable exec.Command / exec.CommandContext call across
//     ALL AST statement/expression types (via ast.Inspect, including DeclStmt,
//     SelectStmt, TypeSwitchStmt, LabeledStmt, SendStmt, FuncLit). Each bound
//     cmd variable must be passed to procutil.HideWindow(v) or detachCmd(v)
//     AFTER its assignment and BEFORE any subsequent reassignment or execution.
func auditGoFileAST(fset *token.FileSet, fileAST *ast.File, rel string) []string {
	var problems []string

	// Guard 1: DETACHED_PROCESS (0x00000008) must never be set outside procutil/hide_windows.go.
	if rel != "procutil/hide_windows.go" {
		ast.Inspect(fileAST, func(n ast.Node) bool {
			switch x := n.(type) {
			case *ast.Ident:
				if strings.EqualFold(x.Name, "detachedProcess") || x.Name == "DETACHED_PROCESS" {
					pos := fset.Position(x.Pos())
					problems = append(problems, fmt.Sprintf("%s:%d references forbidden %s", rel, pos.Line, x.Name))
				}
			case *ast.BasicLit:
				if x.Kind == token.INT && strings.EqualFold(x.Value, "0x00000008") {
					pos := fset.Position(x.Pos())
					problems = append(problems, fmt.Sprintf("%s:%d uses raw DETACHED_PROCESS constant 0x00000008", rel, pos.Line))
				}
			}
			return true
		})
	}

	// Guard 2: Audit every function body (and nested FuncLit bodies independently).
	auditScope := func(scopeName string, body *ast.BlockStmt) {
		var bindings []cmdBinding
		boundCalls := map[*ast.CallExpr]bool{}
		hidePositions := map[string][]token.Pos{}
		execPositions := map[string][]token.Pos{}

		// Map each IfStmt's span so mutually exclusive branches sharing one
		// `cmd` variable before a post-if `HideWindow(cmd)` are tracked accurately.
		var ifStack []token.Pos
		var inspectNode func(n ast.Node)
		inspectNode = func(n ast.Node) {
			if n == nil {
				return
			}
			ast.Inspect(n, func(cur ast.Node) bool {
				if cur == nil {
					return false
				}
				// Skip nested FuncLit here; each FuncLit is audited as its own scope.
				if lit, ok := cur.(*ast.FuncLit); ok && lit.Body != body {
					return false
				}
				if ifStmt, ok := cur.(*ast.IfStmt); ok {
					// Always inspect Init and Cond.
					if ifStmt.Init != nil {
						inspectNode(ifStmt.Init)
					}
					if ifStmt.Cond != nil {
						inspectNode(ifStmt.Cond)
					}
					if !isNonWindowsOSCheck(ifStmt.Cond) && ifStmt.Body != nil {
						ifStack = append(ifStack, ifStmt.Pos())
						inspectNode(ifStmt.Body)
						ifStack = ifStack[:len(ifStack)-1]
					}
					if ifStmt.Else != nil {
						ifStack = append(ifStack, ifStmt.Pos())
						inspectNode(ifStmt.Else)
						ifStack = ifStack[:len(ifStack)-1]
					}
					return false
				}
				switch x := cur.(type) {
				case *ast.AssignStmt:
					for idx, rhs := range x.Rhs {
						call, ok := rhs.(*ast.CallExpr)
						if !ok || !isExecCommandCall(call) {
							continue
						}
						boundCalls[call] = true
						if idx < len(x.Lhs) {
							if lhsID, ok := x.Lhs[idx].(*ast.Ident); ok && lhsID.Name != "_" {
								var branchPos token.Pos
								if len(ifStack) > 0 {
									branchPos = ifStack[0]
								}
								bindings = append(bindings, cmdBinding{
									varName:     lhsID.Name,
									pos:         call.Pos(),
									line:        fset.Position(call.Pos()).Line,
									branchIfPos: branchPos,
								})
								continue
							}
						}
						pos := fset.Position(call.Pos())
						problems = append(problems, fmt.Sprintf("%s:%d %s(): exec.Command assigned to non-identifier without HideWindow", rel, pos.Line, scopeName))
					}
				case *ast.ValueSpec:
					for idx, val := range x.Values {
						call, ok := val.(*ast.CallExpr)
						if !ok || !isExecCommandCall(call) {
							continue
						}
						boundCalls[call] = true
						if idx < len(x.Names) && x.Names[idx] != nil && x.Names[idx].Name != "_" {
							var branchPos token.Pos
							if len(ifStack) > 0 {
								branchPos = ifStack[0]
							}
							bindings = append(bindings, cmdBinding{
								varName:     x.Names[idx].Name,
								pos:         call.Pos(),
								line:        fset.Position(call.Pos()).Line,
								branchIfPos: branchPos,
							})
							continue
						}
						pos := fset.Position(call.Pos())
						problems = append(problems, fmt.Sprintf("%s:%d %s(): var exec.Command without HideWindow", rel, pos.Line, scopeName))
					}
				case *ast.CallExpr:
					if varName, ok := isHideWindowCall(x); ok {
						hidePositions[varName] = append(hidePositions[varName], x.Pos())
					}
					if varName, ok := isCmdExecMethodCall(x); ok {
						execPositions[varName] = append(execPositions[varName], x.Pos())
					}
					if isExecCommandCall(x) && !boundCalls[x] {
						pos := fset.Position(x.Pos())
						problems = append(problems, fmt.Sprintf("%s:%d %s(): direct/chained exec.Command without procutil.HideWindow/detachCmd", rel, pos.Line, scopeName))
					}
				}
				return true
			})
		}
		inspectNode(body)

		// Verify every binding has a HideWindow/detachCmd call on that variable
		// AFTER the binding and BEFORE any subsequent non-mutually-exclusive
		// rebinding or execution of the same variable.
		sort.Slice(bindings, func(i, j int) bool { return bindings[i].pos < bindings[j].pos })
		for i, b := range bindings {
			// Determine upper bound: next binding of the same var NOT in the same if-else tree,
			// or next execution call on the same var after b.pos.
			nextRebind := token.NoPos
			for j := i + 1; j < len(bindings); j++ {
				if bindings[j].varName != b.varName {
					continue
				}
				if b.branchIfPos != token.NoPos && bindings[j].branchIfPos == b.branchIfPos {
					continue
				}
				nextRebind = bindings[j].pos
				break
			}
			firstExec := token.NoPos
			for _, ep := range execPositions[b.varName] {
				if ep > b.pos && (nextRebind == token.NoPos || ep < nextRebind) {
					if firstExec == token.NoPos || ep < firstExec {
						firstExec = ep
					}
				}
			}
			hiddenOK := false
			for _, hp := range hidePositions[b.varName] {
				if hp <= b.pos {
					continue
				}
				if nextRebind != token.NoPos && hp >= nextRebind {
					continue
				}
				if firstExec != token.NoPos && hp >= firstExec {
					continue
				}
				hiddenOK = true
				break
			}
			if !hiddenOK {
				problems = append(problems, fmt.Sprintf(
					"%s:%d %s(): exec.Command binding %q is not hidden via procutil.HideWindow/detachCmd before execution/reassignment",
					rel, b.line, scopeName, b.varName,
				))
			}
		}
	}

	for _, decl := range fileAST.Decls {
		fn, ok := decl.(*ast.FuncDecl)
		if !ok || fn.Body == nil {
			continue
		}
		key := rel + ":" + fn.Name.Name
		if allowedUnflaggedGoExecFuncs[key] {
			continue
		}
		auditScope(fn.Name.Name, fn.Body)
		// Also audit any nested FuncLit closures inside fn.Body.
		ast.Inspect(fn.Body, func(n ast.Node) bool {
			if lit, ok := n.(*ast.FuncLit); ok && lit.Body != nil {
				auditScope(fn.Name.Name+"$func", lit.Body)
			}
			return true
		})
	}
	return problems
}

// TestAllGoInternalExecCallsHideWindowsConsole statically audits every non-test
// Go file under packages/howl/internal/ so every Windows-reachable exec.Command
// or exec.CommandContext binding is passed to procutil.HideWindow (or detachCmd)
// before execution/reassignment, and DETACHED_PROCESS is never referenced.
func TestAllGoInternalExecCallsHideWindowsConsole(t *testing.T) {
	internalDir, err := filepath.Abs("..")
	if err != nil {
		t.Fatalf("resolve internal dir: %v", err)
	}

	fset := token.NewFileSet()
	var problems []string
	filesScanned := 0

	err = filepath.WalkDir(internalDir, func(path string, d fs.DirEntry, walkErr error) error {
		if walkErr != nil {
			return walkErr
		}
		if d.IsDir() || !strings.HasSuffix(d.Name(), ".go") || strings.HasSuffix(d.Name(), "_test.go") {
			return nil
		}
		rel, err := filepath.Rel(internalDir, path)
		if err != nil {
			return err
		}
		rel = filepath.ToSlash(rel)
		if strings.HasSuffix(rel, "_unix.go") || strings.HasSuffix(rel, "_other.go") {
			return nil
		}
		filesScanned++

		fileAST, err := parser.ParseFile(fset, path, nil, parser.ParseComments)
		if err != nil {
			return fmt.Errorf("parse %s: %w", rel, err)
		}
		problems = append(problems, auditGoFileAST(fset, fileAST, rel)...)
		return nil
	})
	if err != nil {
		t.Fatalf("walk failed: %v", err)
	}
	if filesScanned == 0 {
		t.Fatal("no Go files scanned under packages/howl/internal")
	}
	if len(problems) > 0 {
		t.Fatalf("Windows no-flash Go AST audit failed:\n  %s", strings.Join(problems, "\n  "))
	}
}

// TestAuditCatchesUnflaggedExecPatterns is a negative self-test proving the
// AST auditor rejects var-decl spawns, second unhidden reassignments to the
// same variable name, hide-after-run ordering bugs, select/type-switch/label/
// channel-send/closure spawns, and chained exec.Command(...).Output() calls
// for the exact expected reason.
func TestAuditCatchesUnflaggedExecPatterns(t *testing.T) {
	cases := []struct {
		name       string
		wantSubstr string
		src        string
	}{
		{
			name:       "var_decl_unhidden",
			wantSubstr: `exec.Command binding "cmd" is not hidden`,
			src: `package p
import "os/exec"
func f() {
	var cmd = exec.Command("git", "status")
	_ = cmd.Run()
}`,
		},
		{
			name:       "second_cmd_same_name_unhidden",
			wantSubstr: `exec.Command binding "cmd" is not hidden`,
			src: `package p
import (
	"os/exec"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/procutil"
)
func f() {
	cmd := exec.Command("git", "status")
	procutil.HideWindow(cmd)
	_ = cmd.Run()
	cmd = exec.Command("git", "diff")
	_ = cmd.Run()
}`,
		},
		{
			name:       "hide_after_run",
			wantSubstr: `exec.Command binding "cmd" is not hidden`,
			src: `package p
import (
	"os/exec"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/procutil"
)
func f() {
	cmd := exec.Command("git", "status")
	_ = cmd.Run()
	procutil.HideWindow(cmd)
}`,
		},
		{
			name:       "chained_output",
			wantSubstr: `direct/chained exec.Command without procutil.HideWindow/detachCmd`,
			src: `package p
import "os/exec"
func f() {
	_, _ = exec.Command("git", "status").Output()
}`,
		},
		{
			name:       "select_stmt_unhidden",
			wantSubstr: `exec.Command binding "cmd" is not hidden`,
			src: `package p
import "os/exec"
func f(ch chan int) {
	select {
	case <-ch:
		cmd := exec.Command("git", "status")
		_ = cmd.Run()
	}
}`,
		},
		{
			name:       "closure_unhidden",
			wantSubstr: `f$func(): exec.Command binding "cmd" is not hidden`,
			src: `package p
import "os/exec"
func f() {
	fn := func() {
		cmd := exec.Command("git", "status")
		_ = cmd.Run()
	}
	fn()
}`,
		},
		{
			name:       "type_switch_unhidden",
			wantSubstr: `exec.Command binding "cmd" is not hidden`,
			src: `package p
import "os/exec"
func f(v interface{}) {
	switch v.(type) {
	case string:
		cmd := exec.Command("git", "status")
		_ = cmd.Run()
	}
}`,
		},
		{
			name:       "labeled_stmt_unhidden",
			wantSubstr: `exec.Command binding "cmd" is not hidden`,
			src: `package p
import "os/exec"
func f() {
retry:
	cmd := exec.Command("git", "status")
	_ = cmd.Run()
	_ = false
	if false {
		goto retry
	}
}`,
		},
		{
			name:       "send_stmt_unhidden",
			wantSubstr: `direct/chained exec.Command without procutil.HideWindow/detachCmd`,
			src: `package p
import "os/exec"
func f(ch chan *exec.Cmd) {
	ch <- exec.Command("git", "status")
}`,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fset := token.NewFileSet()
			fileAST, err := parser.ParseFile(fset, tc.name+".go", tc.src, 0)
			if err != nil {
				t.Fatalf("parse: %v", err)
			}
			probs := auditGoFileAST(fset, fileAST, "synthetic/"+tc.name+".go")
			if len(probs) == 0 {
				t.Fatalf("expected audit violation for %s, got none", tc.name)
			}
			joined := strings.Join(probs, "\n")
			if !strings.Contains(joined, tc.wantSubstr) {
				t.Fatalf("expected violation containing %q, got:\n%s", tc.wantSubstr, joined)
			}
		})
	}
}
