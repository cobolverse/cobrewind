      * ledger.cbl -- cobrewind's demo: the total comes out 25.00 short.
      * Record it, then ask who changed WS-TOTAL:
      *   cobrewind record examples/ledger.cbl
      *   cobrewind who examples/ledger.cbl WS-TOTAL
       IDENTIFICATION DIVISION.
       PROGRAM-ID. LEDGER.
       DATA DIVISION.
       WORKING-STORAGE SECTION.
       01 WS-TOTAL         PIC S9(7)V99 VALUE 0.
       01 WS-I             PIC 9(2) VALUE 0.
       01 WS-AMOUNTS.
          05 WS-AMT        PIC S9(5)V99 OCCURS 5.
       01 WS-ACCOUNT.
          05 WS-ID         PIC 9(4) VALUE 0.
          05 WS-NAME       PIC X(8) VALUE SPACES.
          05 WS-BAL        PIC S9(5)V99 COMP-3 VALUE 0.
       PROCEDURE DIVISION.
       MAIN.
           MOVE 1042 TO WS-ID
           MOVE "ACME" TO WS-NAME
           MOVE 120.50 TO WS-AMT(1)
           MOVE 75.25 TO WS-AMT(2)
           MOVE 310.00 TO WS-AMT(3)
           MOVE -40.75 TO WS-AMT(4)
           MOVE 99.99 TO WS-AMT(5)
           PERFORM ADD-ALL
           PERFORM APPLY-FEES
           MOVE WS-TOTAL TO WS-BAL
           DISPLAY "account " WS-ID " " WS-NAME
           DISPLAY "total: " WS-TOTAL
           STOP RUN.
       ADD-ALL.
           PERFORM VARYING WS-I FROM 1 BY 1 UNTIL WS-I > 5
               ADD WS-AMT(WS-I) TO WS-TOTAL
           END-PERFORM.
       APPLY-FEES.
           IF WS-TOTAL > 500
               PERFORM LARGE-ACCOUNT-FEE
           END-IF.
       LARGE-ACCOUNT-FEE.
           SUBTRACT 25 FROM WS-TOTAL.
