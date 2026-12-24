package nl.tsym.tackbox.javalint.rules;

import com.github.javaparser.Position;
import com.github.javaparser.ast.CompilationUnit;
import com.github.javaparser.ast.Node;
import com.github.javaparser.ast.body.MethodDeclaration;
import com.github.javaparser.ast.body.TypeDeclaration;
import com.github.javaparser.ast.expr.AnnotationExpr;
import com.github.javaparser.ast.expr.MethodCallExpr;
import com.github.javaparser.ast.expr.NormalAnnotationExpr;
import com.github.javaparser.ast.expr.ObjectCreationExpr;
import com.github.javaparser.ast.stmt.ThrowStmt;
import java.util.ArrayList;
import java.util.List;
import java.util.Set;
import nl.tsym.tackbox.javalint.Finding;
import nl.tsym.tackbox.javalint.Marker;
import nl.tsym.tackbox.javalint.MarkerIndex;

public final class SkipRule {

    public static final String ID = "JV007";
    private static final String MESSAGE = ID + ": run the test or approve a test-skip marker; an early return counts as a pass";
    private static final Set<String> CONDITIONS = Set.of(
            "OnOs", "OnJre", "ForJreRange", "InNativeImage", "If", "IfSystemProperty",
            "IfSystemProperties", "IfEnvironmentVariable", "IfEnvironmentVariables");
    private static final Set<String> ASSUME = Set.of("assumeTrue", "assumeFalse", "assumeNotNull",
            "assumeThat", "assumeNoException", "abort");
    private static final Set<String> ABORTS = Set.of("TestAbortedException", "AssumptionViolatedException");

    public List<Finding> check(String file, CompilationUnit cu, MarkerIndex markers) {
        List<Finding> out = new ArrayList<>();
        for (AnnotationExpr ann : cu.findAll(AnnotationExpr.class)) {
            Node parent = ann.getParentNode().orElse(null);
            if ((parent instanceof MethodDeclaration || parent instanceof TypeDeclaration<?>) && isSkip(ann)) {
                out.add(finding(file, markers, ann));
            }
        }
        for (MethodCallExpr call : cu.findAll(MethodCallExpr.class)) {
            String method = call.getNameAsString();
            if (ASSUME.contains(method) && isAssumption(cu, call, method)) {
                out.add(finding(file, markers, call));
            }
        }
        for (ThrowStmt stmt : cu.findAll(ThrowStmt.class)) {
            if (stmt.getExpression() instanceof ObjectCreationExpr ex) {
                String name = ex.getType().getNameAsString();
                if (ABORTS.contains(name) || isTestNgSkip(cu, ex)) {
                    out.add(finding(file, markers, stmt));
                }
            }
        }
        return out;
    }

    private static boolean isTestNgSkip(CompilationUnit cu, ObjectCreationExpr ex) {
        if (!ex.getType().getNameAsString().equals("SkipException")) return false;
        if (ex.getType().getScope().isPresent()) return ex.getType().asString().equals("org.testng.SkipException");
        return cu.getImports().stream().anyMatch(i -> i.getNameAsString().equals("org.testng.SkipException")
                || (i.isAsterisk() && i.getNameAsString().equals("org.testng")));
    }

    private static boolean isSkip(AnnotationExpr ann) {
        String name = ann.getName().getIdentifier();
        if (name.equals("Disabled") || name.equals("Ignore")) return true;
        if (name.startsWith("Disabled")) return CONDITIONS.contains(name.substring("Disabled".length()));
        if (name.startsWith("Enabled")) return CONDITIONS.contains(name.substring("Enabled".length()));
        return name.equals("Test") && ann instanceof NormalAnnotationExpr test
                && test.getPairs().stream().anyMatch(pair -> pair.getNameAsString().equals("enabled")
                        && pair.getValue().isBooleanLiteralExpr() && !pair.getValue().asBooleanLiteralExpr().getValue());
    }

    private static boolean isAssumption(CompilationUnit cu, MethodCallExpr call, String method) {
        if (call.getScope().isPresent()) {
            String scope = call.getScope().get().toString();
            return scope.equals("Assumptions") || scope.equals("org.junit.jupiter.api.Assumptions")
                    || (!method.equals("abort") && (scope.equals("Assume") || scope.equals("org.junit.Assume")));
        }
        return cu.getImports().stream().filter(i -> i.isStatic()).anyMatch(i -> {
            String target = i.getNameAsString();
            String suffix = i.isAsterisk() ? "" : "." + method;
            return target.equals("org.junit.jupiter.api.Assumptions" + suffix)
                    || (!method.equals("abort") && target.equals("org.junit.Assume" + suffix));
        });
    }

    private static Finding finding(String file, MarkerIndex markers, Node node) {
        Position p = node.getBegin().orElseThrow();
        Marker marker = markers.above(p.line);
        return new Finding(ID, file, p.line, p.column, p.line, p.column, MESSAGE,
                marker != null && marker.kind() == Marker.Kind.TEST_SKIP ? marker : null);
    }
}
