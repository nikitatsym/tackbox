package nl.tsym.tackbox.javalint;

import java.util.HashSet;
import java.util.Set;
import net.sourceforge.pmd.lang.document.TextPos2d;
import net.sourceforge.pmd.lang.java.ast.ASTCompilationUnit;
import net.sourceforge.pmd.lang.java.ast.ASTExpression;
import net.sourceforge.pmd.lang.java.ast.ASTMethodCall;
import net.sourceforge.pmd.lang.java.ast.ASTMethodDeclaration;
import net.sourceforge.pmd.lang.java.ast.ASTMethodReference;
import net.sourceforge.pmd.lang.java.ast.ASTTypeDeclaration;
import net.sourceforge.pmd.lang.java.rule.bestpractices.UnusedPrivateMethodRule;
import net.sourceforge.pmd.lang.java.symbols.JClassSymbol;
import net.sourceforge.pmd.lang.java.types.JTypeMirror;
import net.sourceforge.pmd.lang.java.types.OverloadSelectionResult;
import net.sourceforge.pmd.lang.java.types.TypeOps;
import net.sourceforge.pmd.reporting.RuleViolation;

public final class UnusedPrivateBindingsRule extends UnusedPrivateMethodRule {

    private record Call(String name, int arity) {}

    private final Set<Call> uncertainCalls = new HashSet<>();
    private final Set<TextPos2d> uncertainlyReferenced = new HashSet<>();

    @Override
    public Object visit(ASTCompilationUnit file, Object data) {
        uncertainCalls.clear();
        for (ASTMethodCall call : file.descendants(ASTMethodCall.class).crossFindBoundaries()) {
            if (call.getOverloadSelectionInfo().isFailed()
                    || call.getArguments().children(ASTExpression.class).any(argument ->
                            TypeOps.isUnresolvedOrArray(argument.getTypeMirror()))) {
                uncertainCalls.add(new Call(call.getMethodName(), call.getArguments().size()));
            }
        }
        uncertainlyReferenced.clear();
        file.descendants(ASTMethodReference.class).crossFindBoundaries().forEach(this::addUncertainReference);
        return super.visit(file, data);
    }

    // PMD spares only methods of the class enclosing the reference: https://github.com/pmd/pmd/issues/7579
    private void addUncertainReference(ASTMethodReference reference) {
        OverloadSelectionResult selection = reference.getOverloadSelectionInfo();
        if (!selection.isFailed() && !selection.getMethodType().getSymbol().isUnresolved()) {
            return;
        }
        JTypeMirror named = selection.getTypeToSearch();
        if (named == null || !(named.getSymbol() instanceof JClassSymbol symbol)) {
            return;
        }
        ASTTypeDeclaration declaration = symbol.tryGetNode();
        if (declaration != null) {
            declaration.getDeclarations(ASTMethodDeclaration.class)
                    .filter(method -> method.getName().equals(reference.getMethodName()))
                    .forEach(method -> uncertainlyReferenced.add(method.getReportLocation().getStartPos()));
        }
    }

    boolean hasUncertainCall(String name, int arity) {
        return uncertainCalls.contains(new Call(name, arity));
    }

    boolean hasUncertainReference(RuleViolation violation) {
        return uncertainlyReferenced.contains(violation.getLocation().getStartPos());
    }
}
