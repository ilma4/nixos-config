# Offline candidate for AmdPspSmmV2's 15 constant stores (0x1475..0x14ec).
# Entry: RAX = original stack pointer, R8 = NumberOfCpus (1..16).
# Keep the debug-call arguments intact. Processor 0 is the BSP on BC250.
.intel_syntax noprefix
.text
    lea r10, [rax - 0x80]
    mov r11d, 1
.odds:
    cmp r11, r8
    jae .evens
    mov [r10], r11
    add r10, 8
    add r11d, 2
    cmp r11d, 16
    jb .odds
.evens:
    mov r11d, 2
.next:
    cmp r11, r8
    jae .done
    mov [r10], r11
    add r10, 8
    add r11d, 2
    cmp r11d, 16
    jb .next
.done:
    .org 0x78, 0x90
